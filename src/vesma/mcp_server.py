"""MCP server for Vesma — exposes vesma_* memory tools to Copilot/LLM agents.

Tools: vesma_add (enforces Vesma TagContract), vesma_search, vesma_recall_context,
vesma_agent_recall (M3), vesma_auto_collect_status (per-signal compaction
vector, M7), and others. Auto-collect driven by VESMA_AUTO_COLLECT env var.

MCP SDK 2.x port (#185): the 1.x runtime-decorator API
(``@server.list_tools()`` / ``@server.call_tool()``) was removed in SDK 2.0
(``Server`` no longer exposes those attributes — pip consumers resolving
``mcp>=2`` crashed with ``AttributeError`` and the transport died silently).
The 2.x low-level ``Server`` registers handlers via constructor kwargs
(``on_list_tools`` / ``on_call_tool``); this module keeps the public handler
callables (``list_tools`` / ``call_tool``) importable with their pre-port
signatures for the test suite and thin adapter wrappers that translate
between the handler contract and the SDK request/response models.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:
    from vesma.codemode_bridge import CodeModeBridge

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

from vesma import __version__
from vesma.config import load_settings
from vesma.context_rewrite import ContextRewriteRateLimitError
from vesma.heartbeat import native_heartbeat_tail
from vesma.hooks import HOOK_ACTIONS, dispatch_hook
from vesma.mcp_namespace import (
    AgentNamespaceViolationError,
    McpIdentity,
    NamespaceViolationError,
    assert_rows_owned,
    cross_read_visible,
    current_agent,
    current_identity,
    enforce_agent_arg,
    enforce_agent_tags,
    enforce_bulk_rename_prefixes,
    lax_identity_agent_arg,
    record_owner,
    resolve_identity_agent,
)
from vesma.models import (
    CHECKPOINT_FIELDS,
    AgentRecallQuery,
    MemoryCreate,
    MemorySource,
    MemoryStatus,
    MemoryType,
    TagContractError,
    mint_specialist_tag,
    validate_tag_contract,
)

logger = logging.getLogger(__name__)
_manager: Any = None  # MemoryManager — lazy init to avoid import-time side-effects

# ── Auto-collect mode ──────────────────────────────────────────────────────────
_auto_collect_state = {
    "enabled": os.environ.get("VESMA_AUTO_COLLECT", "").lower() in ("true", "1", "yes", "on"),
}

# ── Tool-name contract (6.0.0) ────────────────────────────────────────────────
# The server registers and accepts the canonical ``vesma_*`` names ONLY.
# 6.0.0 removed the legacy ``mnemos_*`` spellings and the VESMA_MCP_BRAND /
# VESMARO_MCP_BRAND manifest brand switch along with them.


# ── Auto-checkpoint tracking ───────────────────────────────────────────────────
_checkpoint_tracker = {
    "calls_since_save": 0,
    "last_save_ts": 0.0,
}


def _remind_calls() -> int:
    return 6 if _auto_collect_state["enabled"] else 12


def _remind_secs() -> int:
    return 480 if _auto_collect_state["enabled"] else 900


def get_manager() -> Any:
    global _manager
    if _manager is None:
        from vesma.manager import MemoryManager

        _manager = MemoryManager(load_settings())
    return _manager


def _detect_project() -> str:
    """Auto-detect project name from current working directory.

    vesma #400 — normalize at the entry point: a PascalCase folder name
    (``Project-Umbra``) must not become a different store key than the
    same project saved with a typed slug. Same normalization as the
    save/query boundaries (:func:`vesma.models.normalize_project_slug`).
    """
    from vesma.models import normalize_project_slug

    return normalize_project_slug(Path(os.getcwd()).name)


def _emit_codegraph_hint(mgr: Any, args: dict[str, Any]) -> None:
    """PG-0.5 native auto-index hint — the ONE MCP cut-in point.

    Fires on every dispatched tool call (the explicit ``project`` /
    ``project_id`` argument when the tool carries one, the cwd slug
    otherwise) and hands it to ``MemoryManager.codegraph_activity_hint``:
    a non-blocking queue put that may auto-register + background-index
    the project (ADR-0032 wave PG-0.5, owner directive 2026-09-29 —
    zero explicit calls, zero instructions). The hint NEVER raises and
    never blocks the tool call; REST is deliberately not a hint surface
    (no cwd to gate a registration on).
    """
    try:
        project = args.get("project") or args.get("project_id")
        if not isinstance(project, str) or not project.strip():
            project = _detect_project()
        agent = args.get("agent")
        if not isinstance(agent, str) or not agent.strip():
            agent = None
        session = args.get("session")
        if not isinstance(session, str) or not session.strip():
            session = None
        mgr.codegraph_activity_hint(project.strip(), cwd=os.getcwd(), agent=agent, session=session)
    except Exception:
        logger.debug("mcp: codegraph auto-index hint skipped", exc_info=True)


def _checkpoint_reminder() -> str | None:
    """Return a reminder string if it's time to save a checkpoint, else None."""
    calls = _checkpoint_tracker["calls_since_save"]
    elapsed = (
        time.monotonic() - _checkpoint_tracker["last_save_ts"]
        if _checkpoint_tracker["last_save_ts"]
        else 0.0
    )
    if calls >= _remind_calls() or (elapsed > _remind_secs() and calls > 0):
        return (
            f"\n\n⚠️ [vesma] {calls} tool calls since last checkpoint "
            f"({int(elapsed)}s ago). Consider calling vesma_save_context "
            f"to preserve your current progress."
        )
    return None


# ── #456: one-time server-updated notice ─────────────────────────────────────
#
# A mid-session server upgrade is invisible to the sessions it serves.
# On the FIRST tool dispatch after process start the dispatcher compares
# the store meta ``last_reported_server_version`` with the running
# ``__version__``: a difference appends ONE non-blocking line to that
# response and re-stamps the meta ONLY after the notice actually rode a
# response (#464 P3-1 — a failed dispatch keeps the notice pending for
# the next one instead of burning it). Off-resilient by contract — any
# store error skips the notice silently after one warning log, and the
# store check runs at most ONCE per process whatever happens (no
# per-dispatch store reads, no retry storm against a broken store).

SERVER_VERSION_META_KEY = "last_reported_server_version"


class _ServerUpdateState(TypedDict):
    pending: str | None
    checked: bool


_server_update_state: _ServerUpdateState = {"checked": False, "pending": None}


def _reset_server_update_state() -> None:
    """Test seam: re-arm the once-per-process version check."""
    _server_update_state["checked"] = False
    _server_update_state["pending"] = None


def _server_update_hint(mgr: Any) -> str | None:
    """The one-line upgrade notice, at most once per process (#456).

    ``None`` when: already checked this process (and nothing is pending
    delivery), the meta matches the running version, or the store is
    unavailable (fail-open — the notice is a courtesy, never a failure
    mode). A MISSING or non-string meta is a first contact: the
    baseline is written silently, nothing to compare yet.

    The meta re-stamp does NOT happen here (issue #464 P3-1): the
    notice is only RETURNED — if the dispatch that should carry it
    fails, it stays pending and the next dispatch returns it again (the
    notice is never burned unapplied). :func:`_commit_server_update_hint`
    stamps the meta only after the hint actually rode a response."""
    pending: str | None = _server_update_state["pending"]
    if pending is not None:
        return pending  # undelivered notice — retry until it lands
    if _server_update_state["checked"]:
        return None
    _server_update_state["checked"] = True  # one store check per process, whatever happens
    try:
        meta = mgr.sqlite.get_meta(SERVER_VERSION_META_KEY)
        if isinstance(meta, str) and meta == __version__:
            return None
        if isinstance(meta, str):
            hint = f"\n\nvesma server updated: {meta} → {__version__}"
            _server_update_state["pending"] = hint
            return hint
        mgr.sqlite.set_meta(SERVER_VERSION_META_KEY, __version__)
        return None
    except Exception:
        logger.warning("server-update notice skipped (store unavailable)", exc_info=True)
        return None


def _commit_server_update_hint(mgr: Any) -> None:
    """Re-stamp ``last_reported_server_version`` AFTER delivery (#464
    P3-1): the pending notice is dropped first (it rode a response —
    the at-most-once contract holds even if the store write fails), the
    meta write is best-effort bookkeeping (fail-open)."""
    if _server_update_state["pending"] is None:
        return
    _server_update_state["pending"] = None
    try:
        mgr.sqlite.set_meta(SERVER_VERSION_META_KEY, __version__)
    except Exception:
        logger.warning("server-update meta re-stamp skipped (store unavailable)", exc_info=True)


def _track_call(is_save: bool = False) -> None:
    if is_save:
        _checkpoint_tracker["calls_since_save"] = 0
        _checkpoint_tracker["last_save_ts"] = time.monotonic()
    else:
        _checkpoint_tracker["calls_since_save"] += 1


def _auto_collect_instructions(project: str) -> str:
    return (
        "\n\n---\n"
        "## 🔄 Auto-Collect Mode Active\n\n"
        "You MUST follow these rules for the entire session:\n\n"
        "1. **Session start**: You already called vesma_recall_context (good). "
        "Review the context above and continue from where you left off.\n"
        "2. **Save checkpoints**: Call `vesma_save_context` after completing meaningful work, "
        "before switching tasks, or when your context grows large.\n"
        "3. **Store knowledge**: Use `vesma_add` to save any discoveries, patterns, decisions, "
        "architecture insights, gotchas, or reusable knowledge. Tag with "
        f"`project:{project}` and relevant topic tags.\n"
        "4. **Search first**: Before complex work, use `vesma_search` to check if relevant "
        "context was stored in previous sessions.\n"
    )


# ── P1-7 Output token reduction: verbosity steering + effort routing ────────
# Inspired by headroom's output token reduction work. Original implementation.
# These are *hints* injected into tool result framing and passed through to
# the caller — they are not model config changes. New params are optional with
# defaults that preserve the exact pre-P1-7 behaviour (backward compatible).

_VERBOSITY_GUIDANCE: dict[str, str] = {
    "default": "",
    "terse": (
        "\n\n---\n*Output style: terse. Be brief. No preambles, no restated "
        "context, no ceremony. Lead with the result. Omit explanations the "
        "caller already has.*"
    ),
    "minimal": (
        "\n\n---\n*Output style: minimal. Facts only. No prose, no "
        "preambles, no framing. Return the data.*"
    ),
}

_EFFORT_GUIDANCE: dict[str, str] = {
    "low": "\n*Effort: low — routine step, minimal reasoning.*",
    "medium": "",
    "high": "\n*Effort: high — deliberate reasoning, verify before answering.*",
}

# Allowed value sets for validation. Kept in sync with the guidance dicts
# above. Used by _resolve_verbosity / _resolve_effort to detect caller typos
# (e.g. "verbose", "turbo") and fall back gracefully instead of silently
# coercing to an empty hint via a missing dict key.
_VALID_VERBOSITY: frozenset[str] = frozenset(_VERBOSITY_GUIDANCE.keys())
_VALID_EFFORT: frozenset[str] = frozenset(_EFFORT_GUIDANCE.keys())


def _resolve_verbosity(args: dict[str, Any], settings: Any) -> str:
    """Resolve the effective verbosity from args or config default.

    Invalid values (not in ``_VALID_VERBOSITY``) are logged at WARNING and
    fall back to the config default — graceful degradation, never raises.
    This prevents a caller typo (e.g. ``"verbose"``) from silently disabling
    steering via a missing dict key.
    """
    if not settings.output_style.enabled:
        return "default"
    raw = args.get("verbosity")
    if isinstance(raw, str):
        if raw in _VALID_VERBOSITY:
            return raw
        logger.warning(
            "Invalid verbosity %r (valid: %s); falling back to default.",
            raw,
            sorted(_VALID_VERBOSITY),
        )
        return str(settings.output_style.default_verbosity)
    return str(settings.output_style.default_verbosity)


def _resolve_effort(args: dict[str, Any], settings: Any) -> str:
    """Resolve the effective effort hint from args or config default.

    Invalid values (not in ``_VALID_EFFORT``) are logged at WARNING and
    fall back to the config default — graceful degradation, never raises.
    """
    if not settings.output_style.enabled:
        return "medium"
    raw = args.get("effort")
    if isinstance(raw, str):
        if raw in _VALID_EFFORT:
            return raw
        logger.warning(
            "Invalid effort %r (valid: %s); falling back to medium.",
            raw,
            sorted(_VALID_EFFORT),
        )
        return str(settings.output_style.default_effort)
    return str(settings.output_style.default_effort)


def _steering_suffix(args: dict[str, Any], settings: Any) -> str:
    """Build the verbosity + effort guidance suffix appended to tool output.

    Returns "" when verbosity is "default" and effort is "medium" (the
    no-op case), preserving the exact pre-P1-7 output for callers that do
    not pass the new params.
    """
    verbosity = _resolve_verbosity(args, settings)
    effort = _resolve_effort(args, settings)
    return _VERBOSITY_GUIDANCE.get(verbosity, "") + _EFFORT_GUIDANCE.get(effort, "")


# ── Tool listing ───────────────────────────────────────────────────────────────


async def list_tools() -> list[Tool]:
    """Manifest — the canonical ``vesma_*`` tools, unconditionally.

    6.0.0 removed the legacy ``mnemos_*`` spellings: the manifest carries
    the ``vesma_*`` names ONLY and the call path accepts nothing else
    (clients allowlisting ``vesma_*`` must switch to ``vesma_*``).
    """
    return await _canonical_tools()


#: Shared schema fragments of the 10 project-graph tools (ADR-0032 §3.3)
#: — identical across the manifest, so they are defined once.
_GRAPH_PROJECT_PROP: dict[str, str] = {
    "type": "string",
    "description": "Registered project id or name.",
}
_GRAPH_AGENT_PROP: dict[str, str] = {
    "type": "string",
    "description": "Caller agent id (PG7 attribution).",
}
_GRAPH_SESSION_PROP: dict[str, str] = {
    "type": "string",
    "description": "Caller session id (optional).",
}


def _graph_node_kinds() -> tuple[str, ...]:
    """Node kinds of the project graph (ADR-0032 schema) — a lazy import
    keeps the module import graph untouched when the codegraph slice is
    absent (the manifest builder calls it at request time only)."""
    from vesma.storage.code_graph_store import NODE_KINDS

    return NODE_KINDS


async def _canonical_tools() -> list[Tool]:
    """Return the tool manifest (39 tools — stable model-visible contract).

    Pre-2.x this was decorated with ``@server.list_tools()``; the port keeps
    the callable importable with the same zero-arg signature (the test suite
    and ``_on_list_tools`` adapter both call it directly).
    """
    _ac = _auto_collect_state["enabled"]

    _recall_desc = (
        (
            "🔄 [AUTO-COLLECT] MANDATORY: Call this at the START of EVERY conversation/session. "
            "Restores project context from long-term memory. Without this, you lose continuity. "
            "Also call after context window compression."
        )
        if _ac
        else (
            "Recall the latest session context for a project from long-term memory. "
            "Use at the START of every session, after context compression, "
            "or whenever you notice gaps in project state. "
            "Returns the most recent checkpoint with goals, progress, and decisions."
        )
    )

    _save_desc = (
        (
            "🔄 [AUTO-COLLECT] MANDATORY: Call this PROACTIVELY — after meaningful work, "
            "before ending a conversation, when context is large, or before switching tasks. "
            "Captures: goals, completed work, decisions, active files, architecture notes."
        )
        if _ac
        else (
            "Save current session context/checkpoint to long-term memory. "
            "Use PROACTIVELY to preserve: current goals, completed tasks, decisions made, "
            "active file paths, architecture notes. "
            "Call after completing significant work steps or before switching major tasks."
        )
    ) + (
        " Optional `agent`/`session` params are the validated identity channel: "
        "`agent` defaults to 'user'; presenting a `session` binds it to that agent "
        "server-side (first writer wins, later mismatches are rejected)."
    )

    _add_desc = (
        (
            "🔄 [AUTO-COLLECT] Proactively save discoveries, patterns, decisions, gotchas, "
            "and any reusable knowledge. Tags MUST include project:<slug>, agent:<slug>, "
            "and at least one vesma:<subtype> tag."
        )
        if _ac
        else (
            "Add a new entry to long-term memory. "
            "Tags MUST include: project:<slug>, agent:<slug>, and vesma:<subtype>. "
            "Valid subtypes: session, bug-pattern, learning, decision, rule, "
            "open-question, checkpoint, legacy."
        )
    )

    _search_desc = (
        (
            "🔄 [AUTO-COLLECT] Search long-term memory BEFORE doing complex work — "
            "check if relevant facts, decisions, or patterns were stored previously."
        )
        if _ac
        else (
            "Search long-term memory using semantic + full-text hybrid search (RRF). "
            "Only searches 'published' knowledge units by default. "
            "Add status filter to query raw/processing/processed entries."
        )
    )

    tools = [
        Tool(
            name="vesma_search",
            description=_search_desc,
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural language search query"},
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Filter by tags (optional)",
                    },
                    "project": {
                        "type": "string",
                        "description": "Restrict search to a project (optional)",
                    },
                    "agent": {
                        "type": "string",
                        "maxLength": 64,
                        "description": (
                            "Optional caller agent slug (ADR-0035): feeds the "
                            "native awareness heartbeat identity so search calls "
                            "participate in the peer-activity picture. Has NO "
                            "effect on which rows match. Same shape as the "
                            "agent:<slug> tag contract: 1-64 chars [a-z0-9_-]."
                        ),
                    },
                    "task": {
                        "type": "string",
                        "description": (
                            "ADR-0027 Phase 2 (epic #308): optional task scope — "
                            "the BARE slug ([a-z0-9_-]{1,64}, no 'task:' prefix). "
                            "Byte-identical to tags=['task:<slug>'] (the F1 arm-C "
                            "surface): narrows results to entries of that task; "
                            "composes with tags= by intersection (both must hold)."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum results (default: 10)",
                        "default": 10,
                    },
                    "include_raw": {
                        "type": "boolean",
                        "description": (
                            "When true, includes raw/processing entries in results "
                            "(default: false — only published/processed)."
                        ),
                        "default": False,
                    },
                    "refined_only": {
                        "type": "boolean",
                        "description": (
                            "ADR-0019: only entries whose served projection is "
                            "the refined one (pipeline_state='refined'); "
                            "legacy/NULL pipeline_state rows never match."
                        ),
                        "default": False,
                    },
                    "status": {
                        "type": "string",
                        "enum": ["raw", "processing", "processed", "published", "archived"],
                        "description": (
                            "Filter by memory status (optional). Overrides include_raw."
                        ),
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="vesma_add",
            description=_add_desc,
            input_schema={
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "Text content to remember"},
                    "title": {
                        "type": "string",
                        "description": "Short title (auto-generated if omitted)",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Tags. REQUIRED: project:<slug>, agent:<slug>, vesma:<subtype>. "
                            "Optional: task:<slug> (at most one — task scope, ADR-0027), "
                            "severity:, stack:, applyTo:, source: prefixes."
                        ),
                    },
                    "specialist": {
                        "type": "string",
                        "description": (
                            "Optional specialist attribution — the executor ROLE behind "
                            "this write (e.g. 'tech-lead', 'senior-system-engineer'). "
                            "BARE slug, 1-64 chars of [a-z0-9_-], normalized to lowercase; "
                            "the server mints the specialist:<slug> tag itself. Pure "
                            "attribution (ADR-0050 addendum): it never overrides or "
                            "replaces the enforced agent:<slug> identity."
                        ),
                    },
                    "memory_type": {
                        "type": "string",
                        "enum": ["note", "fact", "snippet", "bookmark", "conversation"],
                        "default": "note",
                    },
                    "filter_profile": {
                        "type": "string",
                        "enum": ["log", "terminal", "code", "docs", "web", "default"],
                        "description": "Context Filter profile (M10). Auto-selected if omitted.",
                    },
                },
                "required": ["content", "tags"],
            },
        ),
        Tool(
            name="vesma_filter",
            description=(
                "Run or refresh the context filter on an existing memory. "
                "Useful when auto_filter was off, or to re-filter with a different profile. "
                "Issuance-gated: only published/processed memories are filterable into "
                "context, and the returned clean_content is secret-scanned."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "ID of the memory to filter",
                    },
                    "profile": {
                        "type": "string",
                        "enum": ["log", "terminal", "code", "docs", "web", "default"],
                        "description": "Context Filter profile (auto-selected if omitted)",
                    },
                    "budget": {
                        "type": "integer",
                        "description": "Token budget for truncation (optional)",
                    },
                    "project": {
                        "type": "string",
                        "description": (
                            "Caller project slug — the memory must belong to it "
                            "(mismatch fails closed). Omit for operator semantics."
                        ),
                    },
                },
                "required": ["memory_id"],
            },
        ),
        Tool(
            name="vesma_agent_recall",
            description=(
                "Recall memories filtered by agent identity. "
                "Returns the most recent entries for a specific agent, "
                "optionally scoped to a project and/or a query. (M3)"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "agent": {
                        "type": "string",
                        "description": "Agent slug (e.g. 'cr-security-reviewer')",
                    },
                    "project": {
                        "type": "string",
                        "description": "Optional project scope",
                    },
                    "task": {
                        "type": "string",
                        "description": (
                            "ADR-0027 Phase 2 (epic #308): optional task scope — "
                            "the BARE slug ([a-z0-9_-]{1,64}, no 'task:' prefix). "
                            "Byte-identical to a task:<slug> tag filter (the F1 "
                            "arm-C surface): narrows the agent's entries to one "
                            "task scope."
                        ),
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional FTS/vector query within agent scope",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "description": "Max entries to return",
                    },
                },
                "required": ["agent"],
            },
        ),
        Tool(
            name="vesma_save_context",
            description=_save_desc,
            input_schema={
                "type": "object",
                "properties": {
                    "project": {
                        "type": "string",
                        "description": "Project name (auto-detected from cwd if omitted)",
                    },
                    "goals": {"type": "string", "description": "Current session goals"},
                    "completed": {"type": "string", "description": "What has been completed"},
                    "in_progress": {"type": "string", "description": "What is in progress"},
                    "decisions": {
                        "type": "string",
                        "description": "Key technical decisions and rationale",
                    },
                    "context": {
                        "type": "string",
                        "description": "Other critical context (file paths, architecture, gotchas)",
                    },
                    "agent": {
                        "type": "string",
                        "description": (
                            "Agent identity for this checkpoint — the validated "
                            "identity channel (defaults to 'user'). Must match the "
                            "server-side session→agent binding when a session id is "
                            "supplied."
                        ),
                    },
                    "session": {
                        "type": "string",
                        "description": (
                            "Optional session id binding this checkpoint to a "
                            "conversation. First presentation records the "
                            "session→agent binding server-side; later calls with "
                            "the same session but a different agent are rejected."
                        ),
                    },
                    "task": {
                        "type": "string",
                        "description": (
                            "ADR-0027 Phase 2 (epic #308): optional task scope — "
                            "the BARE slug ([a-z0-9_-]{1,64}, no 'task:' prefix). "
                            "Mints the task:<slug> tag on this checkpoint at the "
                            "save boundary (one mint point, at most one task per "
                            "record); recall it with task= on vesma_recall_context "
                            "/ vesma_search / vesma_list_recent."
                        ),
                    },
                    "specialist": {
                        "type": "string",
                        "description": (
                            "Optional specialist attribution — the executor ROLE "
                            "(e.g. 'tech-lead'). BARE slug, 1-64 chars of [a-z0-9_-], "
                            "lowercased; the save boundary mints the specialist:<slug> "
                            "tag. Pure attribution (ADR-0050 addendum): never overrides "
                            "the enforced agent:<slug> identity."
                        ),
                    },
                    "language": {
                        "type": "string",
                        "enum": ["ru", "en"],
                        "description": (
                            "Primary language of the checkpoint body (vesma-canon "
                            "envelope). Omitted → the server config default; no "
                            "language guessing is performed."
                        ),
                    },
                },
            },
        ),
        Tool(
            name="vesma_recall_context",
            description=_recall_desc,
            input_schema={
                "type": "object",
                "properties": {
                    "project": {
                        "type": "string",
                        "description": "Project name (auto-detected from cwd if omitted)",
                    },
                    "agent": {
                        "type": "string",
                        "maxLength": 64,
                        "description": (
                            "Optional caller agent slug (ADR-0035): feeds the "
                            "native awareness heartbeat identity so recall calls "
                            "participate in the peer-activity picture. Has NO "
                            "effect on which checkpoints return. Same shape as "
                            "the agent:<slug> tag contract: 1-64 chars "
                            "[a-z0-9_-]."
                        ),
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional: specific aspect to focus on",
                    },
                    "task": {
                        "type": "string",
                        "description": (
                            "ADR-0027 Phase 2 (epic #308): optional task scope — "
                            "the BARE slug ([a-z0-9_-]{1,64}, no 'task:' prefix). "
                            "Byte-identical to the checkpoint tag filter plus "
                            "task:<slug> (the F1 arm-C surface): returns only "
                            "checkpoints saved under that task."
                        ),
                    },
                },
            },
        ),
        Tool(
            name="vesma_list_recent",
            description="List the most recent memory entries.",
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 10},
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Filter by tags (optional)",
                    },
                    "project": {"type": "string", "description": "Filter by project"},
                    "task": {
                        "type": "string",
                        "description": (
                            "ADR-0027 Phase 2 (epic #308): optional task scope — "
                            "the BARE slug ([a-z0-9_-]{1,64}, no 'task:' prefix). "
                            "Byte-identical to appending task:<slug> to tags (the "
                            "F1 arm-C surface); composes with tags= by intersection."
                        ),
                    },
                },
            },
        ),
        Tool(
            name="vesma_list_tags",
            description="List all tags in the memory with their counts.",
            input_schema={"type": "object", "properties": {}},
        ),
        Tool(
            name="vesma_tags_rename",
            description=(
                "Bulk rename tags matching from_prefix:<subtype> → "
                "to_prefix:<subtype> across existing memories. Safe: uses "
                "UPDATE (FTS5 stays consistent), dry_run=true by default, "
                "idempotent. Use to migrate gcw: → vesma: tags."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "from_prefix": {
                        "type": "string",
                        "description": "Source prefix, e.g. 'gcw:'",
                    },
                    "to_prefix": {
                        "type": "string",
                        "description": "Target prefix, e.g. 'vesma:'",
                    },
                    "subtypes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional whitelist of subtypes to rename",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": True,
                        "description": "Preview without writing (default true)",
                    },
                    "project": {
                        "type": "string",
                        "description": "Scope to a project slug (optional)",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Scope to an agent slug (optional)",
                    },
                    "invalid_subtypes_to_legacy": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Rename invalid subtypes to <to_prefix>legacy instead of skipping them"
                        ),
                    },
                },
                "required": ["from_prefix", "to_prefix"],
            },
        ),
        Tool(
            name="vesma_tags",
            description=(
                "Bulk tag operations across memories: rename a prefix, "
                "remove tags, or add tags. Action-based dispatch — the "
                "grouped pilot tool (vesma #97). action='rename' is the "
                "same as vesma_tags_rename; 'remove' drops exact (or, "
                "with wildcard=true, prefix-matched) tags; 'add' appends "
                "tags to memories matching a project/agent filter."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["rename", "remove", "add"],
                        "description": (
                            "rename: from_prefix->to_prefix "
                            "(use from_prefix/to_prefix). "
                            "remove: drop tags matching the tags list "
                            "(exact match by default). "
                            "add: append tags to memories matching the "
                            "project/agent filter."
                        ),
                    },
                    "from_prefix": {
                        "type": "string",
                        "description": "Source prefix for rename (e.g. 'gcw:')",
                    },
                    "to_prefix": {
                        "type": "string",
                        "description": "Target prefix for rename (e.g. 'vesma:')",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Tags to remove or add (exact match). "
                            "Required for action='remove' and 'add'."
                        ),
                    },
                    "subtypes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional whitelist filter (rename only)",
                    },
                    "wildcard": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Prefix match (remove) vs exact. rename is prefix-based by design."
                        ),
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": True,
                        "description": "Preview without writing (default true)",
                    },
                    "project": {
                        "type": "string",
                        "description": "Scope to a project slug (optional)",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Scope to an agent slug (optional)",
                    },
                    "invalid_subtypes_to_legacy": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "rename: rename invalid subtypes to "
                            "<to_prefix>legacy instead of skipping them"
                        ),
                    },
                },
                "required": ["action"],
            },
        ),
        Tool(
            name="vesma_ingest_url",
            description="Fetch a web page, extract its content, and save to memory.",
            input_schema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL to fetch and ingest"},
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tags (must include project:, agent:, vesma:)",
                    },
                    "specialist": {
                        "type": "string",
                        "description": (
                            "Optional specialist attribution — the executor ROLE "
                            "(e.g. 'tech-lead'). BARE slug, 1-64 chars of [a-z0-9_-], "
                            "lowercased; the server mints the specialist:<slug> tag. "
                            "Pure attribution (ADR-0050 addendum)."
                        ),
                    },
                },
                "required": ["url", "tags"],
            },
        ),
        Tool(
            name="vesma_ingest_document",
            description=(
                "Ingest a document as chunked memory rows (ADR-0027 Phase 3). "
                "Chunks are born quarantined (untrusted content) and released "
                "by a danger-sweep at ingest-completion; flagged chunks stay "
                "quarantined. NOT a replacement for vesma_ingest_url — that "
                "tool keeps its single-row semantics."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The full document text to chunk and ingest",
                    },
                    "doc_id": {
                        "type": "string",
                        "description": (
                            "Logical document identity (stable across re-ingest; "
                            "a re-ingest of the same doc_id replaces the chunks "
                            "and bumps the doc-chunk cache version in the same "
                            "transaction)"
                        ),
                    },
                    "title": {
                        "type": "string",
                        "description": "Optional document title",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tags (must include project:, agent:, vesma:)",
                    },
                    "source_url": {
                        "type": "string",
                        "description": "Optional provenance URL for the document",
                    },
                    "specialist": {
                        "type": "string",
                        "description": (
                            "Optional specialist attribution — the executor ROLE "
                            "(e.g. 'tech-lead'). BARE slug, 1-64 chars of [a-z0-9_-], "
                            "lowercased; the server mints the specialist:<slug> tag on "
                            "every chunk. Pure attribution (ADR-0050 addendum)."
                        ),
                    },
                },
                "required": ["text", "doc_id", "tags"],
            },
        ),
        Tool(
            name="vesma_watch_start",
            description=(
                "Register a project's code graph for the in-process watch poll "
                "(ADR-0032 §3.2): checks indexed files by mtime+size on an "
                "adaptive interval and reindexes on actual changes. Requires the "
                "operator flags code_graph.enabled and code_graph.watch, an "
                "existing index, and agent attribution. The former "
                "directory-watcher form was an unimplemented stub and is gone."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "Registered project id to watch",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Caller identity (PG7 per-agent attribution)",
                    },
                    "session": {
                        "type": "string",
                        "description": "Optional session id for the audit trail",
                    },
                },
                "required": ["project_id", "agent"],
            },
        ),
        Tool(
            name="vesma_watch_stop",
            description=(
                "Stop one watch registration (by project_id) or ALL of them when "
                "omitted. Idempotent."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "Project to stop watching"}
                },
            },
        ),
        Tool(
            name="vesma_watch_status",
            description=(
                "Report active watch registrations and the last poll outcome per "
                "project (ADR-0032 watch poll)."
            ),
            input_schema={"type": "object", "properties": {}},
        ),
        Tool(
            name="vesma_auto_collect_status",
            description=(
                "Report current compaction-detection signal vector. "
                "Returns per-signal values + composite recommendation. (M7)"
            ),
            input_schema={"type": "object", "properties": {}},
        ),
        Tool(
            name="vesma_stats",
            description="Get Vesma health statistics and memory counts.",
            input_schema={"type": "object", "properties": {}},
        ),
        Tool(
            name="vesma_reprocess",
            description=(
                "Manually trigger the knowledge pipeline to process "
                "raw/processing entries into published knowledge. "
                "Use when vesma_stats shows a large queue_depth."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "agent": {"type": "string"},
                    "limit": {"type": "integer", "default": 100},
                },
            },
        ),
        Tool(
            name="vesma_compress",
            description=(
                "Compress large content (tool output, logs, JSON) with ZERO data "
                "loss. The original is cached in SQLite keyed by its hash; the "
                "compressed output embeds a marker so the LLM can call "
                "vesma_retrieve to fetch the full original back. 70-90% token "
                "reduction. Inspired by headroom's CCR (Apache 2.0)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Content to compress (>=500 chars to cache)",
                    },
                    "profile": {
                        "type": "string",
                        "enum": ["log", "terminal", "code", "docs", "web", "default"],
                        "description": "Filter profile (auto-detected if omitted)",
                    },
                    "project": {
                        "type": "string",
                        "description": "Project slug to scope the cache entry (optional)",
                    },
                    "agent": {
                        "type": "string",
                        "description": (
                            "A2 issuer ledger: your agent slug — recorded as "
                            "the cache entry issuer so strict marker "
                            "validation can later prove the marker was "
                            "minted in your context (optional)"
                        ),
                    },
                    "session": {
                        "type": "string",
                        "description": (
                            "A2 issuer ledger: your session id — recorded "
                            "with the agent slug as the issuer pair "
                            "(optional)"
                        ),
                    },
                },
                "required": ["text"],
            },
        ),
        Tool(
            name="vesma_retrieve",
            description=(
                "Retrieve the original uncompressed content for a CCR marker hash. "
                "If query is omitted: returns the full original. If query is "
                "provided: returns FTS5-ranked snippets from within the cached "
                "original. Use the hash from a [compressed: <hash> | ...] marker. "
                "Issued content is scanned for secrets: matched spans are "
                "redacted (<REDACTED:<pattern>>) in the response, which reports "
                "the count via 'redactions' (0 when clean); the stored original "
                "is preserved unchanged. A2 strict marker validation: pass "
                "validate_marker=true with original_chars (N from the marker) "
                "and your agent/session to require existence + integrity + "
                "issuer-provenance checks before any content is issued "
                "(fail-closed refusal otherwise)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "hash": {
                        "type": "string",
                        "description": "SHA-256 hash from a CCR marker",
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional search query for snippet retrieval",
                    },
                    "snippet_count": {
                        "type": "integer",
                        "default": 5,
                        "description": "Number of snippets when query is provided",
                    },
                    "project": {
                        "type": "string",
                        "description": (
                            "Optional project slug: scope the lookup to this "
                            "project's entries — a hash cached under another "
                            "project is reported as not found"
                        ),
                    },
                    "validate_marker": {
                        "type": "boolean",
                        "description": (
                            "A2 strict mode: validate the marker (existence + "
                            "original_chars integrity + issuer provenance) "
                            "before issuing. Defaults to the "
                            "ccr.validate_markers config knob."
                        ),
                    },
                    "original_chars": {
                        "type": "integer",
                        "description": (
                            "N from the [compressed: <hash> | N→M chars] "
                            "marker — enables the integrity check"
                        ),
                    },
                    "agent": {
                        "type": "string",
                        "description": (
                            "Your agent slug — the trusted issuer context for the provenance check"
                        ),
                    },
                    "session": {
                        "type": "string",
                        "description": (
                            "Your session id — paired with agent as the trusted issuer context"
                        ),
                    },
                },
                "required": ["hash"],
            },
        ),
        Tool(
            name="vesma_align_prefix",
            description=(
                "P1-5 CacheAligner — relocate dynamic content (timestamps, UUIDs, "
                "session ids, tokens) to the end of text so the prefix stays "
                "byte-identical across requests and provider KV caches "
                "(Anthropic cache_control, OpenAI prefix caching) hit. Inspired "
                "by headroom's CacheAligner (Apache 2.0). Original implementation."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "System-prompt-like text to stabilize",
                    },
                    "profile": {
                        "type": "string",
                        "enum": ["code", "docs", "default"],
                        "description": (
                            "Filter profile toggling which dynamic kinds are "
                            "extracted. 'code' skips bare tokens (avoids mangling "
                            "long identifiers). Default extracts all kinds."
                        ),
                    },
                },
                "required": ["text"],
            },
        ),
        Tool(
            name="vesma_assemble_context",
            description=(
                "ADR-0017 D1 provider contract — assemble the model-facing "
                "context block for a pre-LLM-call injection. Fixed pipeline: "
                "hybrid RRF recall (published/processed only, the entry-"
                "invariant status gate) → optional CCR marker expansion → "
                "context filter → MANDATORY secret scan (redacted spans are "
                "counted per block; nothing enters the output unscanned) → "
                "CacheAligner → token budget. Every injected block carries a "
                "provenance line "
                "'[mnemos:<id> project=<slug> status=<status> origin=<source> "
                "pipeline=<phase> v=<n> retrieved=<iso>]' (ADR-0019: pipeline= "
                "is omitted on legacy NULL pipeline_state; origin renders the "
                "server-side source column; v is the marker version). "
                "mode: sync (default) / async (store the result, return a "
                "handle, fetch it on a later call via async_handle) / code / "
                "prose (filter recall candidates by stored content type). "
                "Returns the assembled text, per-block provenance + redaction "
                "counts, token stats, and 'usage_report': {'metrics_id': N} "
                "(the addressee id for the vesma_usage_report tool the "
                "harness calls AFTER its model answered; sync modes only — "
                "an async handle envelope carries no metrics_id)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "session": {
                        "type": "string",
                        "description": (
                            "Caller's session identifier (echoed in the result; "
                            "identifies the assembly, not the memories)."
                        ),
                    },
                    "project": {
                        "type": "string",
                        "description": "Project slug scoping recall and CCR redemption.",
                    },
                    "file": {
                        "type": "string",
                        "description": (
                            "Optional file path: contributes recall query terms "
                            "and pins applyTo-scoped rule memories to the top."
                        ),
                    },
                    "agent": {
                        "type": "string",
                        "description": (
                            "A2: caller's agent slug — paired with session as "
                            "the issuer context for the strict-mode CCR marker "
                            "expansion gate (ccr.validate_markers); without it "
                            "strict deployments skip expansion of issuer-"
                            "stamped markers (the marker stays)."
                        ),
                    },
                    "budget": {
                        "type": "integer",
                        "default": 2048,
                        "description": "Token budget for the assembled block.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["sync", "async", "code", "prose"],
                        "default": "sync",
                        "description": (
                            "sync = return the assembled block now (default); "
                            "async = return a handle, fetch via async_handle; "
                            "code/prose = sync delivery + filter recall "
                            "candidates by stored content type."
                        ),
                    },
                    "expand_ccr": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Enable the optional CCR stage: expand inline "
                            "[compressed: <hash> | ...] markers found in "
                            "recalled content via project-scoped retrieval, "
                            "budget-aware (originals that would not fit stay "
                            "compressed)."
                        ),
                    },
                    "async_handle": {
                        "type": "string",
                        "description": (
                            "Fetch (and pop) a result stored by a previous mode='async' call."
                        ),
                    },
                },
                "required": ["session", "project"],
            },
        ),
        Tool(
            name="vesma_usage_report",
            description=(
                "Phase C usage-loop closure (ADR-0026 §C) — call ONCE per "
                "model turn, AFTER your model answered, to report how a "
                "previous vesma_assemble_context injection was used. THE "
                "CALLER IS THE HARNESS: the assembled window went into a "
                "model call, and this report records what came of it — the "
                "server never self-reports usage. Inputs: metrics_id = the "
                "id from the assemble result's 'usage_report' key (the "
                "assemble call being reported); block_ids_touched = the "
                "opaque block ordinals "
                "'\"<metrics_id>:<i>\"' exactly as they appeared in that "
                "assemble result's blocks — empty list is LEGITIMATE "
                "(the call used nothing); tokens_out = output token count "
                "of the model turn (optional); wrong_tool_flag = true when "
                "the call should not have gone to this tool at all "
                "(optional, default false). Every report is validated "
                "hostile-input style server-side and refused loudly on any "
                "non-conforming shape (unknown metrics_id included)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "metrics_id": {
                        "type": "integer",
                        "description": (
                            "Id of the assemble call being reported — the "
                            "'usage_report' key of that call's "
                            "vesma_assemble_context result."
                        ),
                    },
                    "block_ids_touched": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Opaque injected-block ordinals "
                            "'\"<metrics_id>:<i>\"' the model actually used, "
                            "from the assemble result's blocks. An EMPTY "
                            "list is a legitimate report (touched nothing)."
                        ),
                    },
                    "tokens_out": {
                        "type": "integer",
                        "minimum": 0,
                        "description": (
                            "Optional output token count of the model turn "
                            "built on the injected window."
                        ),
                    },
                    "wrong_tool_flag": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "True when the call should not have gone to this tool at all."
                        ),
                    },
                },
                "required": ["metrics_id", "block_ids_touched"],
            },
        ),
        Tool(
            name="vesma_context_rewrite",
            description=(
                "ADR-0018 on_context_rewrite lifecycle event — the harness "
                "reports that it REWROTE a block of its working context: the "
                "original is stored to long-term memory losslessly (normal "
                "knowledge pipeline: enters raw, context-reachable only after "
                "the pipeline advances it to processed/published; write-path "
                "secret scan auto-tags mnemos:no-federate on a hit). "
                "IDEMPOTENT: the same event re-delivered performs no "
                "duplicate writes (content-addressed event key over "
                "project/agent/session/supersedes/content; the advisory diff "
                "is excluded — it is not load-bearing). VERSION-LESS: no "
                "ordering promise, no version chains — replacement lineage "
                "is a supersedes edge (optional 'supersedes' = memory id of "
                "the replaced block). Rehydrate goes through the EXISTING "
                "scanned/gated channels (vesma_retrieve / "
                "vesma_assemble_context). Set include_marker=true to also "
                "get the CCR compress marker for the original to keep in the "
                "window."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": (
                            "Original text of the replaced context block — "
                            "the source of truth, stored unchanged."
                        ),
                    },
                    "project": {
                        "type": "string",
                        "description": "Project slug (tag project:<slug>).",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Agent slug (tag agent:<slug>).",
                    },
                    "session": {
                        "type": "string",
                        "description": (
                            "Optional session id — provenance metadata and "
                            "part of the idempotency key."
                        ),
                    },
                    "supersedes": {
                        "type": "string",
                        "description": (
                            "Optional memory id of the block being replaced — "
                            "creates the supersedes edge new → old."
                        ),
                    },
                    "diff": {
                        "type": "string",
                        "description": (
                            "Optional advisory was→becomes diff — stored as "
                            "metadata only, never load-bearing."
                        ),
                    },
                    "include_marker": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Also return the CCR compress marker for the "
                            "original (the caller keeps it in its window)."
                        ),
                    },
                },
                "required": ["content", "project", "agent"],
            },
        ),
        Tool(
            name="vesma_hooks",
            description=(
                "ADR-0017 D1 / ADR-0018 lifecycle hooks — the automation "
                "integration points, grouped behind action:enum (vesma #97 "
                "pattern). action='pre_llm_call': assemble the context block "
                "to INJECT before a model call (sync delivery; "
                "context_hint = what the call is about, used as the recall "
                "query; the ADR-0018 entry invariant — secret scan, "
                "provenance, status gate — runs inside the assemble "
                "pipeline). action='on_session_start': recall recent "
                "checkpoints for session bootstrap (content scanned at "
                "issuance on this channel). action='session_start' "
                "(R14.3 compact bridge): INGEST the harness SessionStart "
                "event into the Session Context Ledger as the session's "
                "identity event — source (startup|compact|resume), "
                "session_id, cwd, model, timestamp; fail-closed "
                "validation, transcript_path never persisted. "
                "action='post_tool_call': the autocompression entry point "
                "— when auto_compress resolves true (per-call argument, "
                "else the hooks.auto_compress config knob, default "
                "false), the tool output is compressed via CCR and the "
                "marker-headed compressed_text is returned for the "
                "caller to SUBSTITUTE in its window. IDENTITY MANDATE "
                "(A2 register N2): session+project+agent are required on "
                "every call — post_tool_call compression always threads "
                "(agent, session) onto the cache row so strict marker "
                "validation can later prove provenance; identity-less "
                "compression would mint unverifiable rows."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": list(HOOK_ACTIONS),
                        "description": (
                            "pre_llm_call: assemble the pre-model-call "
                            "injection block. on_session_start: recall "
                            "recent checkpoints. session_start: ingest "
                            "the SessionStart event into the ledger "
                            "(R14.3). post_tool_call: compress tool "
                            "output (autocompression, opt-in)."
                        ),
                    },
                    "session": {"type": "string", "description": "Caller session id."},
                    "project": {"type": "string", "description": "Project slug."},
                    "agent": {
                        "type": "string",
                        "description": "Caller agent slug (issuer identity).",
                    },
                    "hook_event_name": {
                        "type": "string",
                        "description": (
                            "session_start only: the harness event name (expected 'SessionStart')."
                        ),
                    },
                    "source": {
                        "type": "string",
                        "description": (
                            "session_start only: the harness source (startup | compact | resume)."
                        ),
                    },
                    "session_id": {
                        "type": "string",
                        "description": (
                            "session_start only: the payload session id "
                            "— must equal the route session when "
                            "provided (fail-closed)."
                        ),
                    },
                    "cwd": {
                        "type": "string",
                        "description": "session_start only: the working directory.",
                    },
                    "model": {
                        "type": "string",
                        "description": "session_start only: the model id.",
                    },
                    "timestamp": {
                        "type": "string",
                        "description": (
                            "session_start only: the event timestamp (ISO-8601, fail-closed)."
                        ),
                    },
                    "context_hint": {
                        "type": "string",
                        "description": (
                            "pre_llm_call only: what the upcoming model call "
                            "is about — used as the recall query instead of "
                            "the derived project/file term."
                        ),
                    },
                    "file": {
                        "type": "string",
                        "description": (
                            "pre_llm_call only: optional file path (recall "
                            "terms + applyTo rule pinning)."
                        ),
                    },
                    "task": {
                        "type": "string",
                        "description": (
                            "pre_llm_call only (ADR-0027 Phase 0): optional "
                            "task scope — the bare task slug "
                            "([a-z0-9_-]{1,64}, no 'task:' prefix). Narrows "
                            "recall to rows tagged task:<slug> (intersection "
                            "doctrine: a task condition only narrows, never "
                            "widens; tail-only — pinned prefixes and the "
                            "provenance format are untouched)."
                        ),
                    },
                    "budget": {
                        "type": "integer",
                        "default": 2048,
                        "description": "pre_llm_call only: token budget.",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 5,
                        "description": "on_session_start only: checkpoint count.",
                    },
                    "tool_name": {
                        "type": "string",
                        "description": "post_tool_call only: the tool that ran.",
                    },
                    "output_text": {
                        "type": "string",
                        "description": ("post_tool_call only: the raw tool output to compress."),
                    },
                    "auto_compress": {
                        "type": "boolean",
                        "description": (
                            "post_tool_call only: per-call override of the "
                            "hooks.auto_compress knob."
                        ),
                    },
                    "profile": {
                        "type": "string",
                        "description": (
                            "post_tool_call only: optional filter profile hint for the compression."
                        ),
                    },
                    "deadline_ms": {
                        "type": "number",
                        "description": (
                            "post_tool_call only (ADR-0053 B1.2): the "
                            "synchronous compression budget in ms — absent "
                            "resolves to the hooks.post_tool_call_deadline_ms "
                            "knob (default 300); 0 disables the timebox."
                        ),
                    },
                    "include_awareness": {
                        "type": "boolean",
                        "description": (
                            "pre_llm_call/on_session_start only (vesma #254): "
                            "compose the awareness delta/presence section — "
                            "appended LAST, never pinnable, cursor advances "
                            "on pre_llm_call only. ADR-0035 W1 default: "
                            "AUTO — composes when "
                            "awareness.native_heartbeat_mode is canary/on, "
                            "off otherwise; an explicit boolean overrides."
                        ),
                    },
                },
                "required": ["action", "session", "project", "agent"],
            },
        ),
        Tool(
            name="vesma_awareness",
            description=(
                "Awareness pre-flight (vesma #254, R3): presence + delta + "
                "conflict-hints for PARALLEL sessions over one project. Call "
                "BEFORE risky operations (writes to a component/task another "
                "active session may have claimed — the PR #224 contract: a "
                "release closed by a parallel session that was invisible). "
                "action='pre_flight' returns server-observed neighbor "
                "activity (observed facts) and their self-reported goals "
                "(unverified peer claims, labeled separately) plus lexical "
                "conflict-hints against my last checkpoint goal, plus the "
                "swarm v0a/v0b operational picture ('picture': same-project "
                "peers — agent id, last activity, record count in the "
                "900s window, checkpoint presence; counts/ids/timestamps "
                "only, never any peer content; swarm v0b adds the peer's "
                "CLAIMED active task slug ('task', from its most recent "
                "task:-tagged row) — a self-reported claim rendered in a "
                "separate labeled [unverified] sub-section, never in the "
                "observed facts). Presence "
                "claims are self-reported by peers and unverified; do not "
                "abstain from work based on presence without operator "
                "coordination — awareness supplies DATA, decisions stay "
                "with the agent. Queries are rate-capped per (project, "
                "agent) — over-limit degrades to a 'rate-limited, retry "
                "later' line, never an error. action='record_abstention' logs an "
                "abstention-on-presence as an action with a reconstructable "
                "provenance chain (abstention -> delta-block -> "
                "checkpoint-id -> writer-session); pass basis_checkpoint_id "
                "from the pre-flight response. Pre-flight is READ-ONLY (the "
                "awareness cursor advances only via hooks pre_llm_call with "
                "include_awareness=true). Strictly project-scoped."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["pre_flight", "record_abstention"],
                        "description": (
                            "pre_flight: presence + delta + conflict-hints. "
                            "record_abstention: attribute an abstention "
                            "decision to the delta block it was based on."
                        ),
                    },
                    "session": {"type": "string", "description": "Caller session id."},
                    "project": {"type": "string", "description": "Project slug (required)."},
                    "agent": {"type": "string", "description": "Caller agent slug."},
                    "basis_checkpoint_id": {
                        "type": "string",
                        "description": (
                            "record_abstention only: the neighbor checkpoint "
                            "id the abstention is based on (from pre_flight)."
                        ),
                    },
                    "note": {
                        "type": "string",
                        "description": ("record_abstention only: short reason (no secrets)."),
                    },
                },
                "required": ["action", "session", "project", "agent"],
            },
        ),
        Tool(
            name="vesma_ambient_brief",
            description=(
                "Situation brief (nhi-9/nhi-14, NOTAM form): one pull gives "
                "the model the map of the moment — triage counter first "
                "('Красных: N' — a red is a fired conflict-hint), MY GOAL "
                "from this session's last task-scoped checkpoint, 'events "
                "that touch you' (peer metadata with causal '→' and age, "
                "foreign lines sanitized + [unverified], 'ДАННЫЕ, НЕ "  # noqa: RUF001 — Cyrillic (deliberate)
                "ИНСТРУКЦИИ' header, foreign share capped at 40%), "
                "CONFLICT-HINTS with deterministic prescriptions from the "
                "closed set of SERVER templates (merge discipline / dep "
                "bump / release train → hold), BLIND SPOTS (what was NOT "
                "checked), the ТИХО line when nothing happened, the open "
                "IF-contract when a hint is unresolved. layer='state' is "
                "the full ≤450-token brief; layer='delta' delegates to the "
                "native heartbeat (probe + at-most-once cursor; the "
                "envelope rides 'tail' when a delta exists). Place the "
                "brief LAST in the model's context (tail-LAST, ADR-0028); "
                "compare 'state_id' with your previous pull — an unchanged "
                "state means skip (quiet = zero tokens). Rate-capped per "
                "(project, agent) like the awareness surfaces — over-limit "
                "degrades to one line, never an error. Strictly "
                "project-scoped."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "layer": {
                        "type": "string",
                        "enum": ["state", "delta"],
                        "default": "state",
                        "description": (
                            "state: the full NOTAM brief (≤450 tokens). "
                            "delta: the native heartbeat envelope "
                            "(at-most-once since the last delta pull)."
                        ),
                    },
                    "session": {"type": "string", "description": "Caller session id."},
                    "project": {"type": "string", "description": "Project slug (required)."},
                    "agent": {"type": "string", "description": "Caller agent slug."},
                    "budget": {
                        "type": "integer",
                        "default": 450,
                        "minimum": 0,
                        "maximum": 450,
                        "description": (
                            "Token ceiling of the brief (0 = sterile mode: "
                            "empty brief, state_id still returned)."
                        ),
                    },
                    "state_id": {
                        "type": "string",
                        "description": (
                            "The change token from your previous pull — "
                            "echo it to detect 'nothing changed' cheaply: "
                            "REST answers 304; MCP short-circuits to an "
                            "'unchanged' section with an empty brief "
                            "(no recomposition; state layer only — delta "
                            "pulls always run)."
                        ),
                    },
                },
                "required": ["session", "project", "agent"],
            },
        ),
        Tool(
            name="vesma_export",
            description=(
                "Export memories to a JSON file. Writes the "
                "result to disk and returns metadata only (path, memory_count, "
                "format, bytes) — the content is NOT returned inline (stdio "
                "transport limitation). Thin wrapper over the CLI export logic. "
                "Inherits #86 federation defence: excludes mnemos:no-federate "
                "records and redacts detected secrets in passing records; also "
                "excludes DELETED (tombstoned) memories — an agent-facing "
                "export never ships deleted content. format='sqlite' (full "
                "database snapshot) is operator-only and refused here. "
                "When encrypt=true the passphrase is read from the "
                "VESMA_EXPORT_PASSPHRASE environment variable — never pass the "
                "passphrase value in the tool arguments (it would appear in logs)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "format": {
                        "type": "string",
                        "enum": ["json"],
                        "default": "json",
                        "description": (
                            "json = metadata-only export with filters. "
                            "'sqlite' (full snapshot) is operator-only and "
                            "refused on the agent surface."
                        ),
                    },
                    "compress": {
                        "type": "string",
                        "enum": ["none", "gzip"],
                        "default": "none",
                        "description": "Compression mode (zstd is CLI-only).",
                    },
                    "project": {
                        "type": "string",
                        "description": "Filter by project slug (json only).",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Filter by agent slug (json only).",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["raw", "processing", "processed", "published", "archived"],
                        "description": "Filter by memory status (json only).",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Filter by tags (json only).",
                    },
                    "since": {
                        "type": "string",
                        "description": (
                            "ISO-8601 timestamp — only memories created on or "
                            "after this date (json only)."
                        ),
                    },
                    "until": {
                        "type": "string",
                        "description": (
                            "ISO-8601 timestamp — only memories created before "
                            "this date (json only)."
                        ),
                    },
                    "encrypt": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "When true, encrypt the output with the passphrase "
                            "from the VESMA_EXPORT_PASSPHRASE env var."
                        ),
                    },
                    "output_path": {
                        "type": "string",
                        "description": "Absolute path where the export file is written.",
                    },
                },
                "required": ["output_path"],
            },
        ),
        Tool(
            name="vesma_import",
            description=(
                "Import memories from an export file (merge or restore mode). "
                "Thin wrapper over the CLI import logic. Inherits #86 import "
                "validation: rejects schema drift, oversized content, invalid "
                "tags; logs prompt-injection patterns at WARNING without blocking. "
                "Restore mode is destructive (wipes all existing data) and "
                "requires confirm=true. For encrypted inputs the passphrase is "
                "read from the environment variable NAMED by passphrase_env "
                "(never the value itself — passing the value in arguments would "
                "leak it into logs)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "source_path": {
                        "type": "string",
                        "description": "Absolute path to the export file to import.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["merge", "restore"],
                        "default": "merge",
                        "description": (
                            "merge = insert new / skip-or-overwrite existing; "
                            "restore = wipe all then import (requires confirm=true)."
                        ),
                    },
                    "overwrite": {
                        "type": "boolean",
                        "default": False,
                        "description": "Overwrite existing memories (merge mode only).",
                    },
                    "confirm": {
                        "type": "boolean",
                        "default": False,
                        "description": "Required true for restore mode (hard gate).",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": False,
                        "description": "Validate without writing; returns a validation report.",
                    },
                    "passphrase_env": {
                        "type": "string",
                        "description": (
                            "Name of the environment variable holding the "
                            "decryption passphrase (NOT the value)."
                        ),
                    },
                },
                "required": ["source_path"],
            },
        ),
        Tool(
            name="vesma_workflow",
            description=(
                "Workflow lifecycle management for a memory (vesma #96). "
                "Separates mutable workflow state (open/in-progress/blocked/"
                "resolved/done/withdrawn) from append-only tag classification. "
                "Action-based dispatch — same pattern as vesma_tags. "
                "'set' transitions the status through a server-enforced state "
                "machine (blocked->done is forbidden; terminal states are final), "
                "acquires/releases a lock, and records every transition in an "
                "audit log. 'get' returns the current status + lock owner. "
                "'history' returns the audit trail. Guardrails: stale-lock "
                "auto-release (>24h), idempotent transitions (no-op on same "
                "status), force-unlock (requires reason), per-memory rate limit."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["set", "get", "history"],
                        "description": (
                            "set: transition status (requires memory_id, to, actor). "
                            "get: return current status + lock. "
                            "history: return the audit trail."
                        ),
                    },
                    "memory_id": {
                        "type": "string",
                        "description": "Target memory id.",
                    },
                    "to": {
                        "type": "string",
                        "enum": [
                            "open",
                            "in-progress",
                            "blocked",
                            "resolved",
                            "done",
                            "withdrawn",
                        ],
                        "description": (
                            "Target status (action='set' only). blocked->done is "
                            "forbidden — a blocked memory must resolve first."
                        ),
                    },
                    "actor": {
                        "type": "string",
                        "description": (
                            "Free-form actor id (Phase 1 weak identity — NO "
                            "authn/authz). Required for action='set'."
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "default": "",
                        "description": "Human-readable reason. Required when force=true.",
                    },
                    "force": {
                        "type": "boolean",
                        "default": False,
                        "description": "Override a lock held by another actor (requires reason).",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 50,
                        "description": "Max history rows (action='history' only).",
                    },
                },
                "required": ["action", "memory_id"],
            },
        ),
        # ── project graph, 10 tools (ADR-0032 §3.3 / contract §3.3) ────────
        # Master flag settings.code_graph.enabled (default OFF): the tools
        # stay in the manifest, every call answers a disabled error —
        # the same gate shape as auto-collect's description swap above.
        Tool(
            name="vesma_index_project",
            description=(
                "Index a REGISTERED project root into the shared project "
                "graph (ADR-0032). Full or incremental; serialized per "
                "project (a concurrent call gets 'in-progress' status). "
                "PG2: only a project registered in the projects table is "
                "accepted — arbitrary paths are refused. PG7: limits are "
                "fail-closed, the run is audited with your agent id. "
                "Returns the result plus a staleness summary."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "Registered project id or unique name.",
                    },
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                    "incremental": {
                        "type": "boolean",
                        "default": True,
                        "description": "Skip work when nothing changed (default true).",
                    },
                    "reason": {"type": "string", "description": "Audit reason (optional)."},
                },
                "required": ["project_id", "agent"],
            },
        ),
        Tool(
            name="vesma_project_graph_status",
            description=(
                "Project-graph status for one registered project: node/edge/"
                "file volumes, freshness (fresh %, last_indexed_at), parse "
                "failures ('clean ≠ proof' — they stay visible) and the "
                "poisoned-file count (PG3); a poisoned set made entirely "
                "of test-fixture paths carries a `hints` line pointing at "
                "code_graph.secret_allowlist. Read-only, audited."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": _GRAPH_PROJECT_PROP,
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                },
                "required": ["project_id", "agent"],
            },
        ),
        Tool(
            name="vesma_search_graph",
            description=(
                "Search the project graph by name / qualified name / path "
                "(substring; exact hits outrank prefix, prefix outranks "
                "substring). Hybrid (W-H): when the symbol graph has ZERO "
                "hits, a bounded read-only literal scan of the registered "
                "root answers with match_kind:'literal' rows "
                "(path/line/snippet, secrets-redacted) and a "
                "fallback_used:true marker (absent on symbol hits; "
                "disable via code_graph.literal_fallback). "
                "Flag-gated walk section (ADR-0038, "
                "code_graph.search_walk, default off): when enabled, a "
                "separate walk: {origins, nodes, edges, truncated, "
                "epoch, walk_cursor/has_more} section answers the "
                "hits' neighbourhood (in+out, depth ≤ 2, PG1 rows, "
                "never mixed into results; its own walk_cursor page). "
                "Token contract: max_output_tokens 128-1M (default "
                "3200), whole-row drops, strictly advancing cursor, "
                "has_more (results cursor + the walk section's own "
                "walk_cursor); signatures are opt-in via "
                "include_signature. Read-only, audited per agent."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": _GRAPH_PROJECT_PROP,
                    "query": {"type": "string", "description": "Name/qname/path substring."},
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                    "kind": {
                        "type": "string",
                        "enum": list(_graph_node_kinds()),
                        "description": "Filter by node kind (optional).",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 50,
                        "description": "Max ranked rows per page.",
                    },
                    "cursor": {
                        "type": "integer",
                        "default": 0,
                        "description": "Page cursor from the previous call.",
                    },
                    "walk_cursor": {
                        "type": "integer",
                        "default": 0,
                        "description": "Walk-section page cursor from the previous call.",
                    },
                    "max_output_tokens": {
                        "type": "integer",
                        "default": 3200,
                        "description": "Output budget (128-1M); 4 UTF-8 bytes per token ceiling.",
                    },
                    "include_signature": {
                        "type": "boolean",
                        "default": False,
                        "description": "Opt-in detail flag: include signatures.",
                    },
                },
                "required": ["project_id", "query", "agent"],
            },
        ),
        Tool(
            name="vesma_trace_path",
            description=(
                "BFS over project_edges from one symbol. Resolution: an "
                "exact qname traces directly; a bare tail (e.g. "
                "'update_fields') that resolves UNIQUELY also traces; an "
                "AMBIGUOUS tail returns a ranked candidate list "
                "(candidates:true, candidate_list with qname/kind/path/"
                "lines, max 10) plus a hint to re-run with the qualified "
                "name — a helpful payload, not an error; a missing symbol "
                "is a clear not-found. Depth ≤ 2, per-node fanout cap, "
                "total-work cap (the ADR-0030 walk discipline). Token "
                "contract applies."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": _GRAPH_PROJECT_PROP,
                    "qname": {
                        "type": "string",
                        "description": "Symbol qualified name (exact or unique tail).",
                    },
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                    "depth": {
                        "type": "integer",
                        "default": 2,
                        "description": "BFS depth, 1-2.",
                    },
                    "max_output_tokens": {
                        "type": "integer",
                        "default": 3200,
                        "description": "Output budget (128-1M).",
                    },
                },
                "required": ["project_id", "qname", "agent"],
            },
        ),
        Tool(
            name="vesma_get_file_outline",
            description=(
                "Symbol outline of one indexed file (kinds, names, qnames, "
                "line ranges; signatures included — shapes, never bodies, "
                "PG1). Path is repo-relative and must stay inside the "
                "registered root (PG2). Parse failures ride along as an "
                "honesty marker. Token contract applies."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": _GRAPH_PROJECT_PROP,
                    "path": {"type": "string", "description": "Repo-relative file path."},
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                    "cursor": {"type": "integer", "default": 0, "description": "Page cursor."},
                    "max_output_tokens": {
                        "type": "integer",
                        "default": 3200,
                        "description": "Output budget (128-1M).",
                    },
                },
                "required": ["project_id", "path", "agent"],
            },
        ),
        Tool(
            name="vesma_get_code_snippet",
            description=(
                "Read a line range FROM DISK for an indexed file (PG4): "
                "mtime+size+sha256 verified against the indexed record — a "
                "divergence yields a staleness marker, never content; the "
                "range is secret-scanned at issuance and ANY hit refuses "
                "fail-closed. Poisoned files (hit the secrets detector at "
                "index time) are refused permanently — only "
                "vesma_delete_graph_project clears them. No snippet cache. "
                "Token contract applies (whole-line drops)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": _GRAPH_PROJECT_PROP,
                    "path": {"type": "string", "description": "Repo-relative file path."},
                    "start_line": {"type": "integer", "description": "First line (1-based)."},
                    "end_line": {"type": "integer", "description": "Last line inclusive."},
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                    "max_output_tokens": {
                        "type": "integer",
                        "default": 3200,
                        "description": "Output budget (128-1M).",
                    },
                },
                "required": ["project_id", "path", "start_line", "end_line", "agent"],
            },
        ),
        Tool(
            name="vesma_check_graph_coverage",
            description=(
                "Batch coverage check: per-path verdict indexed / stale / "
                "parse-error / unindexed / poisoned (coverage honesty — "
                "trust is NOT here; verify with vesma_get_code_snippet)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": _GRAPH_PROJECT_PROP,
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Repo-relative paths to check.",
                    },
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                },
                "required": ["project_id", "paths", "agent"],
            },
        ),
        Tool(
            name="vesma_get_graph_schema",
            description=(
                "The project-graph contract card for agents: node/edge "
                "kinds, token contract, index and trace limits, schema "
                "version; an optional project adds its volumes."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "Registered project id or name (optional).",
                    },
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                },
                "required": ["agent"],
            },
        ),
        Tool(
            name="vesma_list_graph_projects",
            description=(
                "Registered projects joined with their index status "
                "(volumes, poisoned count, last_indexed_at); "
                "registered-but-never-indexed stays visible."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                },
                "required": ["agent"],
            },
        ),
        Tool(
            name="vesma_delete_graph_project",
            description=(
                "Drop a project's graph INDEX (sidecar data). A LIVE "
                "registration keeps its project entity in the main DB; "
                "a GHOST registration (root missing on disk) is removed "
                "ENTIRELY — index AND registration row — behind the "
                "evidence gate: confirm=true plus confirm_name echoing "
                "the project name. The ONLY operation that clears the "
                "poisoned set (PG3 'forever'). Audited with a reason."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": _GRAPH_PROJECT_PROP,
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                    "reason": {"type": "string", "description": "Audit reason (optional)."},
                    "confirm": {
                        "type": "boolean",
                        "description": (
                            "Required true to delete a GHOST registration "
                            "(registered root missing on disk). A live-root "
                            "delete purges the index only and needs no gate."
                        ),
                    },
                    "confirm_name": {
                        "type": "string",
                        "description": (
                            "Echo of the project name — required together "
                            "with confirm for a ghost deletion."
                        ),
                    },
                },
                "required": ["project_id", "agent"],
            },
        ),
        Tool(
            name="vesma_register_project",
            description=(
                "Register a project root for the code graph (#454) — the "
                "answer to 'not registered' refusals. The root must exist "
                "on disk, be absolute, carry a packaging manifest "
                "(pyproject.toml/setup.py/package.json/go.mod/Cargo.toml) "
                "or a .git, and not be $HOME/the filesystem root. "
                "Idempotent when the root is already registered (audit "
                "manual-register-reused). Attaches a root to an existing "
                "pathless project; a name already registered at ANOTHER "
                "root is refused (moved roots: 'vesma graph repoint'). "
                "Explicit registration does NOT count against "
                "auto_register_max_projects (that cap bounds the auto "
                "path only). Audited as manual-register."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "Project id or name to register.",
                    },
                    "root": {
                        "type": "string",
                        "description": "Absolute path to the project root on disk.",
                    },
                    "agent": _GRAPH_AGENT_PROP,
                    "session": _GRAPH_SESSION_PROP,
                },
                "required": ["project_id", "root", "agent"],
            },
        ),
    ]
    tools.append(_vesma_code_tool(api_reference=_codemode_api_reference(tools)))
    return tools


def _codemode_api_reference(tools: list[Tool]) -> str:
    """The sandbox docstring API digest (spec §4.1, deterministic)."""
    from vesma.codemode_stubs import generate_api_reference

    return generate_api_reference(tools)


def _vesma_code_tool(*, api_reference: str) -> Tool:
    """The ``vesma_code`` manifest entry — one schema instead of 41.

    Wave-1 MVP (spec §5): the description carries the sandbox
    contract and the docstring API reference (the "package.json-like"
    digest). The execution stage is per-agent policy-gated since the
    enablement slice (owner directive 2026-12-03 — the A/B prep-reg
    gate cancelled): non-admitted agents keep the fail-closed
    fallback envelope; the CODE is complete and battery-tested.
    """
    from vesma.codemode import RUN_ERROR_REASONS

    description = (
        "Execute BATCHED memory/graph operations as one call (CodeMode). "
        "Either `code` — a TypeScript program in an isolated throwaway "
        "sandbox (write plain statements, `await` freely; the typed API "
        "object `vesma` from the reference below is in scope) — or "
        "`operations`, a direct batch of {verb, args} executed "
        "server-side with the same enforcement. Reads AND the audited "
        "phase-2 mutations (each carries a mini threat model; the "
        "workflow surface is exposed WITHOUT force). Everything is "
        "allowlisted (default-DENY), capped (wall-time, per-call "
        "timeouts, step budget, output <= max_output_chars, batch "
        "budget) and secret-scanned fail-closed; idempotent repeats are "
        "served from an anti-zombie cache. Results come back as the "
        "structured envelope {status, reason, run_id, detail} plus "
        "`output` on success (code mode) or `summary` + `results` "
        "(operations mode); aborted runs carry `partial.executed` — "
        "what DID run; error reasons: " + ", ".join(RUN_ERROR_REASONS) + ".\n\n" + api_reference
    )
    return Tool(
        name="vesma_code",
        description=description,
        input_schema={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": (
                        "TypeScript program body. Plain statements; the final "
                        "`return` value is the run output. The typed sandbox "
                        "API object `vesma` (see the reference below) is in "
                        "scope; each method takes ONE args object. "
                        "Mutually exclusive with `operations`."
                    ),
                },
                "operations": {
                    "type": "array",
                    "description": (
                        "Direct batch mode: a list of {verb, args} operations "
                        "executed server-side through the same enforcement "
                        "path, answered with {status, run_id, summary, "
                        "results}. Mutually exclusive with `code`."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "verb": {"type": "string"},
                            "args": {"type": "object"},
                        },
                        "required": ["verb", "args"],
                    },
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Optional wall-time cap in seconds (1-30, default 30).",
                },
            },
            # The wire contract is «code OR operations» (board 76ec02b3):
            # a top-level required:["code"] made MCP clients reject the
            # operations mode BEFORE the call ever left the client. NO
            # top-level required instead of an anyOf clause — an
            # anyOf(required code, required operations) makes the call
            # carrying NEITHER schema-invalid, i.e. the client would
            # again pre-empt the server's structured answer; without a
            # required the empty call is SENT and fails closed at the
            # handler with protocol_error/missing_code (below) — the
            # machine envelope the caller can act on.
        },
    )


# ── vesma_code bridge wiring (CodeMode wave 1) ────────────────────────────────

#: One bridge per manager instance: the kill-switch latch lives for the
#: process lifetime of the manager (the ratified manual reset is a
#: restart); a swapped manager (test isolation) gets a fresh bridge.
_CODEMODE_BRIDGE: tuple[int, CodeModeBridge] | None = None


def _build_codemode_bridge(mgr: Any) -> CodeModeBridge:
    """Wire the bridge from settings (runtime pin, caps, journal)."""
    from pathlib import Path as _Path

    from vesma.codemode_bridge import BridgeCaps, CodeModeBridge, IdempotencyCache, StageGuard
    from vesma.codemode_sandbox import SandboxLaunch

    cfg = mgr.settings.codemode
    caps = BridgeCaps(
        wall_time_sec=float(cfg.wall_time_sec),
        per_call_timeout_sec=float(cfg.per_call_timeout_sec),
        max_steps=cfg.max_steps,
        max_output_chars=mgr.settings.hooks.max_output_chars,
        max_batch_ops=cfg.max_batch_ops,
    )
    launch: Any = None
    if cfg.sandbox_deno_path:
        launch = SandboxLaunch(
            runtime_path=_Path(cfg.sandbox_deno_path),
            expected_sha256=cfg.sandbox_deno_sha256,
            v8_max_old_space_mb=cfg.v8_max_old_space_mb,
        )
    cache = IdempotencyCache(
        ttl_sec=float(cfg.cache_ttl_sec),
        max_entries=cfg.cache_max_entries,
    )
    guard = StageGuard(
        cap_overrun_max_per_window=cfg.m6_cap_overrun_max_per_window,
        zombie_max_per_window=cfg.m6_zombie_max_per_window,
        window_sec=float(cfg.m6_window_sec),
    )
    return CodeModeBridge(
        caps=caps,
        launch=launch,
        events=mgr.record_codemode_event,
        verbs=mgr.record_verb_vitals,
        cache=cache,
        guard=guard,
    )


def _get_codemode_bridge() -> CodeModeBridge:
    global _CODEMODE_BRIDGE
    mgr = get_manager()
    key = id(mgr)
    if _CODEMODE_BRIDGE is None or _CODEMODE_BRIDGE[0] != key:
        _CODEMODE_BRIDGE = (key, _build_codemode_bridge(mgr))
    return _CODEMODE_BRIDGE[1]


async def _handle_vesma_code_text(args: dict[str, Any]) -> str:
    """The ``vesma_code`` handler — the envelope seam (§4.1 fallback).

    NEVER raises: every failure is the structured envelope. The
    execution stage is POLICY-gated (A-8 (b); owner directive
    2026-12-03 — enablement on live traffic, the A/B prep-reg stage
    cancelled): it executes only for an agent whose W3 request identity
    (:func:`vesma.mcp_namespace.current_agent` — the same source the
    identity gate publishes per ``/mcp`` request) satisfies the
    acceptance matrix — ``codemode.enabled`` AND
    ``codemode.execution_stage == "on"`` AND the agent_id listed in
    ``codemode.enabled_agents``. Everyone else keeps the fallback as
    their path: other agents, the identity-less planes (stdio/CLI/REST
    never publish the contextvar), and the stage-off posture — the
    fallback envelope + its cheap journal row, byte-identical to the
    wave-1 refusal. All enforcement downstream of the policy (caps,
    allowlist, secret scan, kill switch, journal) is the bridge's and
    is NOT bypassed by the policy.
    """
    import uuid as _uuid

    mgr = get_manager()
    cfg = mgr.settings.codemode
    bridge = _get_codemode_bridge()
    run_id = _uuid.uuid4().hex

    envelope: dict[str, Any]
    output: Any = None
    if not cfg.enabled:
        mgr.record_codemode_event(
            kind="fallback", run_id=run_id, meta={"reason": "sandbox_missing"}
        )
        envelope = {
            "status": "error",
            "reason": "sandbox_missing",
            "run_id": run_id,
            "detail": "codemode_disabled",
        }
    elif not _execution_permitted(cfg):
        # The per-agent policy refusal — same cheap fallback row the
        # stage-off posture always wrote (the §4.1 seam classes are
        # the journal's closed reason enum; the POLICY distinction
        # lives in the config plane, not in a new meta key).
        mgr.record_codemode_event(
            kind="fallback", run_id=run_id, meta={"reason": "sandbox_missing"}
        )
        envelope = {
            "status": "error",
            "reason": "sandbox_missing",
            "run_id": run_id,
            "detail": "execution_stage_off",
        }
    else:
        timeout = args.get("timeout_sec")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 30:
            timeout = None
        operations = args.get("operations")
        if operations is not None:
            # the batch envelope (the «1-3 messages» server half):
            # {status, reason, run_id, detail, summary, results} — the
            # machine contract documented in codemode_bridge.run_batch.
            batch = await bridge.run_batch(operations, wall_time_sec=timeout)
            envelope = batch.to_dict()
        else:
            code = args.get("code")
            if not isinstance(code, str) or not code.strip():
                envelope = {
                    "status": "error",
                    "reason": "protocol_error",
                    "run_id": run_id,
                    "detail": "missing_code",
                }
            else:
                outcome = await bridge.run(code, wall_time_sec=timeout)
                # dict[str, Any] constructor: keep the WIDE envelope type —
                # the partial/output keys below are additive and not str.
                envelope = dict[str, Any](outcome.envelope.to_dict())
                if outcome.envelope.status == "ok":
                    output = outcome.output
                elif outcome.partial is not None:
                    # A-4 full partiality: an ADDITIVE key on the error
                    # envelope — what the aborted run managed to do
                    # (the fixed four-key envelope shape is untouched).
                    envelope["partial"] = outcome.partial
    if output is not None:
        envelope["output"] = output
    return json.dumps(envelope, default=str, ensure_ascii=False)


def _execution_permitted(cfg: Any) -> bool:
    """The per-agent stage policy — the ONE permission decision.

    True ⟺ the caller's W3 request identity (``current_agent()``) is a
    known agent listed in ``cfg.enabled_agents`` AND the master switch
    ``cfg.execution_stage`` is ``"on"``. ``codemode.enabled`` is checked
    by the caller BEFORE this (the observability kill switch governs
    the whole plane, policy included). Fail-closed by construction:
    ``None``/empty identity (stdio, CLI, any non-gated plane) never
    matches the allowlist — the fallback stays the universal default.
    """
    agent = current_agent()
    return bool(agent) and cfg.execution_stage == "on" and agent in cfg.enabled_agents


# ── Tool call handler ──────────────────────────────────────────────────────────


_KNOWN_TOOLS_CACHE: frozenset[str] | None = None

#: ADR-0053 B1.0 finding fix (slice B1.2) — set by the ``vesma_retrieve``
#: dispatch branch when the manager returned a REFUSED issuance shape
#: (``refused: true``: secret detected under ``ccr.retrieve_refuse_on_secret``,
#: marker validation, scanner error). The ``call_tool`` verb shell reads it
#: AFTER the dispatch: a refused issuance is withheld content, not a clean
#: delivery — the verb row carries ``status='error'`` instead of 'ok'.
#: ``verb_metrics.status`` is a born-final CHECK ``('ok','error')`` (the
#: D-0002 discipline forbids widening a live sidecar's SQL CHECK), so the
#: 'refused' nuance lives HERE: error-status + the response body's
#: ``reason``. Task-context scoped: concurrent tool calls never bleed.
_RETRIEVE_REFUSED: ContextVar[bool] = ContextVar("vesma_retrieve_refused", default=False)
#: Cascade Q4-5: set by the vesma_code total-envelope when the handler
#: failed internally — call_tool's verb row records status="error" instead
#: of a green 'ok' for a failed call (telemetry must see sandbox-adjacent
#: breakage).
_VESMA_CODE_FAILED: ContextVar[bool] = ContextVar("vesma_code_failed", default=False)


async def _known_tool_names() -> frozenset[str]:
    """Registered tool names — the verb cardinality allowlist (m2).

    A client-supplied unknown name collapses to the fixed verb
    ``unknown``: Prometheus label cardinality must stay bounded
    (RL-S2), the raw name is never stored. Cached after the first
    successful call; a list_tools failure is never memoized — the next
    call retries (cascade S3-1).
    """
    global _KNOWN_TOOLS_CACHE
    if _KNOWN_TOOLS_CACHE is None:
        try:
            _KNOWN_TOOLS_CACHE = frozenset(t.name for t in await list_tools())
        except Exception:
            # Cascade S3-1/D3-5/K3-5: do NOT memoize the failure — an empty
            # frozenset cached here would permanently disarm the D2-5 head
            # refusal and blind the verb ledger for the process lifetime.
            # Return an UNCACHED empty set (callers get a valid frozenset;
            # the head check fails open, the next call retries) and log
            # loudly so the degradation is visible.
            logger.warning(
                "tool manifest unavailable (list_tools failed) — the "
                "unknown-name pre-check is skipped for this call and will retry"
            )
            return frozenset()
    return _KNOWN_TOOLS_CACHE


def _sanitize_echo(name: str) -> str:
    """Make a caller-supplied name safe to echo into a refusal body.

    Strips non-printable characters (control chars, ESC, DEL — the
    ANSI/OSC terminal-injection class, CWE-150; ``isprintable()`` already
    excludes DEL, the explicit clause is deliberate belt-and-braces) and
    caps the length, so a crafted tool name cannot forge multi-line
    "server" output in the operator's transcript (cascade S2-2). The
    render sites are the unknown-tool refusal and the search-branch
    status echo.
    """
    cleaned = "".join(ch for ch in name if ch.isprintable() and ch != "\x7f")
    return cleaned[:120] if cleaned else "<unnamed>"


def _sanitize_detail(text: str) -> str:
    """Sanitize an exception message for a caller-facing error body.

    Cascade S3-3 (CWE-209): the generic-catch render keeps the
    REMEDIATION text (validation ValueErrors carry the caller's fixing
    hint — the reject-LOUD contract) but must not leak filesystem paths
    or control characters: absolute-path-looking spans are redacted and
    control chars stripped. Tracebacks never ride this channel (the full
    exception goes to the server log).
    """
    import re as _re

    cleaned = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = "".join(ch for ch in cleaned if ch.isprintable())
    # Absolute-looking path spans only (leading / or drive-letter backslash
    # form): relative pointers ("scripts/gen-proto.sh"), fractions and
    # dates survive; POSIX, dotfile and Windows-style paths redact.
    cleaned = _re.sub(r"(?:/|\\)[\w.\-]+(?:(?:/|\\)[\w.\-]+)+", "<path>", cleaned)
    return cleaned[:600]


#: W2 hint-gating (archcom 149def1f, the audit's dead-hint class): the
#: specialist-attribution hint rides ONLY the surfaces whose inputSchema
#: actually declares a ``specialist`` parameter — on every other surface
#: the tip sends the caller into a schema that cannot accept it. A static
#: frozenset (cheap, sync-readable from the render site) pinned against the
#: LIVE manifest by tests/test_w2_lax_attribution.py::TestHintGating — the
#: set must stay exactly equal to the schema-derived set, so a future
#: schema change that adds/removes ``specialist`` fails the pin until this
#: constant is updated in the same wave.
_SPECIALIST_PARAM_SURFACES: frozenset[str] = frozenset(
    {
        "vesma_add",
        "vesma_save_context",
        "vesma_ingest_url",
        "vesma_ingest_document",
    }
)


async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    """Time one MCP tool call, record it as a verb, attach the heartbeat.

    Thin shell over :func:`_call_tool_dispatch` — every tool, including
    ``vesma_assemble_context``, lands in the verb ledger here (the
    assemble row is a SEPARATE plane written inside the assemble
    handler: ledger says who/what/how-long, the domain table says what
    was assembled — two planes of fact, not double counting).

    W2a (ADR-0035): this is also the SINGLE injection point of the
    native awareness heartbeat — one appended ``TextContent`` after the
    handler (canary/on modes only; ``off``/``shadow`` leave the response
    bytes untouched). The heartbeat glue never raises and never alters
    the dispatch result.
    """
    import time as _time

    t0 = _time.monotonic()
    # Wave-0 M11/A-6 fix (card 8671e11d): the verb ledger carries the
    # CALL's identity — the coverage classifier's verb window is keyed
    # (project, agent) and every vesma tool args carries both when the
    # caller threads them; identity-less tools (vesma_stats) stay
    # anonymous (None, None), which is the honest shape. Same pick
    # discipline as the heartbeat identity: strings only.
    args_proj = arguments.get("project") if isinstance(arguments, dict) else None
    args_agent = arguments.get("agent") if isinstance(arguments, dict) else None
    verb_project = args_proj if isinstance(args_proj, str) and args_proj else None
    verb_agent = args_agent if isinstance(args_agent, str) and args_agent else None
    # ADR-0053 B1.2: reset the refused flag for THIS call (a task's
    # context is reused across sequential awaits — never inherit the
    # previous call's verdict).
    refused_token = _RETRIEVE_REFUSED.set(False)
    code_failed_token = _VESMA_CODE_FAILED.set(False)
    try:
        result = await _call_tool_dispatch(name, arguments)
    except Exception:
        with contextlib.suppress(Exception):  # telemetry never masks the error
            get_manager().record_verb_vitals(
                surface="mcp",
                verb=name if name in await _known_tool_names() else "unknown",
                status="error",
                latency_ms=(_time.monotonic() - t0) * 1000,
                project=verb_project,
                agent=verb_agent,
            )
        raise
    finally:
        retrieve_refused = _RETRIEVE_REFUSED.get()
        _RETRIEVE_REFUSED.reset(refused_token)
        vesma_code_failed = _VESMA_CODE_FAILED.get()
        _VESMA_CODE_FAILED.reset(code_failed_token)
    with contextlib.suppress(Exception):  # guest contract
        get_manager().record_verb_vitals(
            surface="mcp",
            verb=name if name in await _known_tool_names() else "unknown",
            # ADR-0053 B1.0 finding fix (slice B1.2): a REFUSED
            # issuance (withheld content — secret refuse, marker
            # validation, scanner error) is an error-row call, never a
            # clean 'ok'. The born-final verb CHECK admits no
            # 'refused' status (live-sidecar CHECK widening is
            # forbidden), so the nuance rides the error status; the
            # response body's reason stays the human/audit surface.
            status="error" if (retrieve_refused or vesma_code_failed) else "ok",
            latency_ms=(_time.monotonic() - t0) * 1000,
            project=verb_project,
            agent=verb_agent,
        )
    # W2a (ADR-0035): native awareness heartbeat — the single injection
    # point. Returns the tail text (canary/on) or None (off / shadow /
    # suppressed); never raises, never touches `result` bytes. The
    # TextContent lives HERE — ADR-0023 keeps the mcp SDK inside this
    # module only.
    heartbeat_text = native_heartbeat_tail(name, arguments)
    if heartbeat_text is not None:
        result = [*result, TextContent(type="text", text=heartbeat_text)]
    return result


async def _call_tool_dispatch(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    """Dispatch a tool call and wrap the result in TextContent.

    Pre-2.x this was decorated with ``@server.call_tool()``; the port keeps
    the callable importable with the same ``(name, arguments)`` signature
    (the test suite drives it directly).

    6.0.0: the canonical ``vesma_*`` names dispatch as-is; no legacy
    ``mnemos_*`` normalisation exists any more — an unknown name falls
    through to the dispatch error reporting the name the caller used.
    """
    _track_call(is_save=(name == "vesma_save_context"))
    if name == "vesma_code":
        # The envelope is a MACHINE contract (§4.1 fallback seam: the
        # harness parses {status, reason, run_id, detail}) — it must
        # never carry the checkpoint reminder or the upgrade notice
        # appended, so this branch bypasses the suffix machinery. It also
        # sits OUTSIDE the dispatch try-block, so per the never-raises
        # envelope discipline (cascade S2-3) the handler must be TOTAL:
        # wrap it against the escape band — an unexpected internal failure
        # surfaces as the structured error envelope, never as a
        # wire-escaping exception (store paths/SDK text on the wire to an
        # authenticated peer).
        try:
            return [TextContent(type="text", text=await _handle_vesma_code_text(arguments))]
        except Exception as exc:
            # Cascade Q3-2/K3-1: the failure rides the FIXED four-key
            # machine envelope ({status, reason, run_id, detail}) with the
            # contract vocabulary (status "error"; "INTERNAL" is
            # out-of-vocabulary and the harness fallback seam cannot
            # classify it), a minted run_id for correlation, and a
            # sanitized detail — the full traceback goes to the server
            # log only (the wire must not carry store paths/SDK text).
            import uuid

            run_id = uuid.uuid4().hex
            _VESMA_CODE_FAILED.set(True)  # cascade Q4-5: the verb row records 'error'
            logger.exception("Tool vesma_code failed (run_id=%s): %s", run_id, exc)
            return [
                TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "status": "error",
                            "reason": "internal_error",
                            "run_id": run_id,
                            "detail": "internal_failure",
                        },
                        default=str,
                        ensure_ascii=False,
                    ),
                )
            ]
    reminder = _checkpoint_reminder()
    # #456: the one-time upgrade notice rides the FIRST dispatch of the
    # process (checked once, fail-open on any store error).
    try:
        update_hint = _server_update_hint(get_manager())
    except Exception:
        update_hint = None

    try:
        result = await _dispatch(name, arguments)
    except NamespaceViolationError as exc:
        # ADR-0050 W3 — the enforced agent:<slug> namespace is
        # reject-LOUD: a typed, distinct result (never a silent strip and
        # never the generic error rendering) so a harness whose client
        # tags disagree with its token identity finds out immediately.
        # Fix-slice 2026-11-06 (owner directive): an AGENT-IDENTITY mint
        # on a WRITE (AgentNamespaceViolationError — a client-authored
        # agent:<slug> tag or a foreign owner argument) is the canonical
        # "harness hardcoded its specialist role into the identity tag"
        # mistake since the specialist-attribution addendum, so the
        # render carried the fixing hint as its second sentence.
        # W2 hint-gating (archcom 149def1f): the hint now rides ONLY the
        # surfaces whose inputSchema declares ``specialist`` (_SPECIALIST_
        # PARAM_SURFACES, manifest-pinned) — on every other surface the
        # tip named a parameter the schema cannot accept (the audit's
        # dead-hint class). The row-ownership refusals (assert_rows_owned
        # / enforce_bulk_rename_prefixes — base class) stay hintless as
        # before: a foreign-ROW mutation has no specialist-shaped fix;
        # vesma_import additionally downgrades to the base class on
        # purpose (a bulk RESTORE cannot be fixed per-row).
        # Cascade wave-4: typed violations carry the reject-LOUD remediation
        # (the sanctioned namespace, the specialist hint) — _sanitize_detail
        # (600 cap, path redaction) keeps it whole; _sanitize_echo's 120
        # cap truncates the message before the sanctioned namespace.
        text = f"❌ Namespace violation (ADR-0050):\n{_sanitize_detail(str(exc))}"
        if isinstance(exc, AgentNamespaceViolationError) and name in _SPECIALIST_PARAM_SURFACES:
            text = (
                f"{text}\n"
                "Hint: to record yourself as the executor (a role), pass the "
                'specialist parameter instead — e.g. specialist="tech-lead" '
                "(attribution only; the agent: tag is minted server-side from "
                "your token)."
            )
        return [TextContent(type="text", text=text)]
    except TagContractError as exc:
        tag_text = f"❌ Tag contract violation:\n{_sanitize_detail(str(exc))}"
        return [TextContent(type="text", text=tag_text)]
    except Exception as exc:
        logger.exception("Tool %s failed: %s", name, exc)
        # Cascade S3-3 (CWE-209): this in-catch render is NOT covered by
        # the SEC-1 escape-band acceptance. The body keeps the REMEDIATION
        # text (validation ValueErrors carry the caller's fixing hint —
        # the reject-LOUD contract) but exception text is sanitized:
        # control chars stripped, path-like spans redacted, tracebacks
        # never riding (full detail in the server log). The ❌ prefix
        # keeps the isError mapping and the replay classification intact.
        return [
            TextContent(
                type="text",
                text=f"❌ Error: {_sanitize_detail(str(exc))}",
            )
        ]

    text = (
        result if isinstance(result, str) else json.dumps(result, default=str, ensure_ascii=False)
    )
    # Cascade D3-6: refusal-family bodies (❌-prefixed) are suffix-EXEMPT —
    # the same carve-out the vesma_code machine contract has. A refusal
    # body is one line naming the failure and nothing else; appending the
    # ⚠️ reminder / upgrade notice would (a) break the exact-equality
    # CWE-209 pins against suite ORDER (the fixture, not the product,
    # kept them stable) and (b) forge multi-line "server" output after a
    # failure line. The suffixes keep riding SUCCESS bodies only.
    # Cascade D4-2 (recorded, NOT silently fixed): dict bodies DO carry
    # the suffixes when the reminder is armed, which breaks json.loads
    # for strict machine consumers — the clean fix is separate-TextContent
    # delivery (the heartbeat pattern), a wire-contract change owned by
    # the archcom open question (store escalation card 20280615,
    # project:vesma). The #464 upgrade-notice pins require notice delivery
    # on dict bodies today, so the exemption cannot extend silently.
    if not text.startswith("❌"):
        if update_hint:
            text += update_hint
            # #464 P3-1: the meta re-stamp lands only when the notice
            # actually rode a response — a failed dispatch above left it
            # pending and the next dispatch delivers it instead.
            _commit_server_update_hint(get_manager())
        if reminder:
            text += reminder
    return [TextContent(type="text", text=text)]


# ── #84 federation export/import handlers ────────────────────────────────────
#
# Thin wrappers over cli/export.py::run_export and cli/import_.py::run_import.
# Both underlying functions are already clean callables (no Typer ctx), so no
# refactoring was required. The wrappers:
#   * validate the MCP arguments,
#   * read passphrases from the environment (never from args — per
#     sensitive-data.instructions.md args appear in MCP logs),
#   * write the export to disk and return metadata only (no inline content —
#     stdio transport cannot carry binary or large JSON inline),
#   * enforce the restore-mode confirm gate.


def _handle_awareness(mgr: Any, args: dict[str, Any]) -> dict[str, Any]:
    """``vesma_awareness`` action dispatch (vesma #254, R3).

    Boundary type guards (the ``vesma_hooks`` pattern): a malformed
    caller gets a clean error dict; ValueError from the awareness
    boundary (project=None fail-closed, bad cursor, bogus abstention
    basis) maps to the same shape. Thin wrapper over the
    ``vesma.awareness`` core (the one-core-over-three-surfaces rule).
    """
    from vesma.awareness import pre_flight_snapshot, record_abstention

    awr_action = args.get("action")
    if awr_action not in ("pre_flight", "record_abstention"):
        return {"error": "action must be one of: pre_flight, record_abstention"}
    awr_session = args.get("session")
    if not isinstance(awr_session, str) or not awr_session.strip():
        return {"error": "session is required and must be a non-empty string"}
    awr_project = args.get("project")
    if not isinstance(awr_project, str) or not awr_project.strip():
        return {"error": "project is required and must be a non-empty string"}
    awr_agent = args.get("agent")
    if not isinstance(awr_agent, str) or not awr_agent.strip():
        return {"error": "agent is required and must be a non-empty string"}
    try:
        if awr_action == "record_abstention":
            basis = args.get("basis_checkpoint_id")
            note = args.get("note")
            if not isinstance(basis, str) or not basis.strip():
                return {"error": "record_abstention requires 'basis_checkpoint_id'"}
            if note is not None and not isinstance(note, str):
                return {"error": "note must be a string when provided"}
            return record_abstention(
                mgr,
                project=awr_project,
                agent=awr_agent,
                session=awr_session,
                basis_checkpoint_id=basis,
                note=note,
            )
        result = pre_flight_snapshot(mgr, project=awr_project, agent=awr_agent, session=awr_session)
        result["note"] = (
            "read-only pre-flight; the awareness cursor advances only via "
            "hooks pre_llm_call with include_awareness=true"
        )
        return result
    except ValueError as exc:
        return {"error": str(exc)}


def _handle_ambient_brief(mgr: Any, args: dict[str, Any]) -> dict[str, Any]:
    """``vesma_ambient_brief`` dispatch (nhi-9/nhi-14, NOTAM form).

    Boundary type guards (the ``vesma_awareness`` pattern): a malformed
    caller gets a clean error dict; ValueError from the compose boundary
    (identity-less, bad layer/budget) maps to the same shape. Thin
    wrapper over :func:`vesma.ambient.compose_ambient` — the ONE core
    over the REST/MCP surfaces (the parity contract). The clock rides
    :func:`vesma.ambient.surface_now` — the single sanctioned read (the
    compose path itself is clock-injected and source-pinned).

    Cascade hardening (accept-after-fix, 2026-10-09): identity length
    caps at the MCP input (P2-3 — a giant string would land in the
    brief-cache key), and the echoed ``state_id`` short-circuits an
    unchanged state (Q-P2-3) to a cheap «unchanged» envelope without a
    full recomposition — the state layer only; a delta pull always runs
    (its heartbeat cursor is at-most-once, skipping is the caller's
    business).
    """
    from vesma.ambient import IDENTITY_MAX_CHARS, compose_ambient, current_state_id, surface_now

    amb_layer = args.get("layer", "state")
    if amb_layer not in ("state", "delta"):
        return {"error": "layer must be one of: state, delta"}
    amb_session = args.get("session")
    if not isinstance(amb_session, str) or not amb_session.strip():
        return {"error": "session is required and must be a non-empty string"}
    amb_project = args.get("project")
    if not isinstance(amb_project, str) or not amb_project.strip():
        return {"error": "project is required and must be a non-empty string"}
    amb_agent = args.get("agent")
    if not isinstance(amb_agent, str) or not amb_agent.strip():
        return {"error": "agent is required and must be a non-empty string"}
    for label, value in (
        ("session", amb_session),
        ("project", amb_project),
        ("agent", amb_agent),
    ):
        if len(value) > IDENTITY_MAX_CHARS:
            return {"error": f"{label} must be at most {IDENTITY_MAX_CHARS} characters"}
    amb_budget = args.get("budget", 450)
    if (
        not isinstance(amb_budget, int)
        or isinstance(amb_budget, bool)
        or not (0 <= amb_budget <= 450)
    ):
        return {"error": "budget must be an integer in [0, 450]"}
    amb_state_id = args.get("state_id")
    if amb_state_id is not None and not isinstance(amb_state_id, str):
        return {"error": "state_id must be a string"}
    # Cascade Q-P2-3: the schema promises a cheap «nothing changed»
    # check — honor it. One single-row probe; a probe fault falls
    # through to the full compose (its degrade contract owns faults).
    if amb_layer == "state" and amb_state_id:
        try:
            current = current_state_id(mgr, project=amb_project)
        except Exception:
            current = None
        if current is not None and amb_state_id == current:
            return {
                "brief": "",
                "state_id": current,
                "sections": ["unchanged"],
                "meta": {
                    "layer": "state",
                    "unchanged": True,
                    "redactions": 0,
                    "foreign_share": 0.0,
                    "tokens_est": 0,
                    "rate_limited": False,
                    "degraded": False,
                    "sterile": False,
                    "cached": False,
                },
                "tail": None,
            }
    try:
        return compose_ambient(
            mgr,
            amb_layer,
            session=amb_session,
            project=amb_project,
            agent=amb_agent,
            budget=amb_budget,
            now=surface_now(),
        )
    except ValueError as exc:
        return {"error": str(exc)}


def _handle_export(mgr: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Dispatch helper for the ``vesma_export`` tool."""
    from vesma.cli.export import CompressMode, ExportFilter, ExportFormat, run_export

    output_path_str = args.get("output_path")
    if not output_path_str or not isinstance(output_path_str, str):
        return {"error": "output_path is required and must be a string"}
    output_path = Path(output_path_str)
    if not output_path.is_absolute():
        return {"error": f"output_path must be absolute, got: {output_path}"}

    fmt_str = args.get("format", "json")
    try:
        fmt = ExportFormat(fmt_str)
    except ValueError as exc:
        return {"error": f"Invalid format '{fmt_str}': {exc}"}

    # Stage 1 delete (F2, cascade review 2026-10-20): the MCP tool is an
    # AGENT-facing surface. The sqlite snapshot is the WHOLE database —
    # tombstoned rows, the deletion journal, workflow locks — so it must
    # never leave through an agent-reachable path. Operator surfaces only.
    if fmt == ExportFormat.SQLITE:
        return {
            "error": (
                "format='sqlite' is operator-only: the full snapshot carries "
                "deleted (tombstoned) memories and the deletion journal, which "
                "an agent-facing surface must not export. Use the CLI "
                "`vesma export --format sqlite` at the operator console."
            )
        }

    compress_str = args.get("compress", "none")
    try:
        compress = CompressMode(compress_str)
    except ValueError as exc:
        return {"error": f"Invalid compress '{compress_str}': {exc}"}

    # ── Filters (json only; sqlite ignores them) ──────────────────────────
    status_str = args.get("status")
    status: MemoryStatus | None = None
    if status_str:
        try:
            status = MemoryStatus(status_str)
        except ValueError as exc:
            return {"error": f"Invalid status '{status_str}': {exc}"}

    since_raw = args.get("since")
    until_raw = args.get("until")
    since_dt = _parse_iso_arg(since_raw) if since_raw else None
    until_dt = _parse_iso_arg(until_raw) if until_raw else None
    if since_raw and since_dt is None:
        return {"error": f"Invalid since timestamp: {since_raw}"}
    if until_raw and until_dt is None:
        return {"error": f"Invalid until timestamp: {until_raw}"}

    filt = ExportFilter(
        project=args.get("project"),
        agent=args.get("agent"),
        status=status,
        tags=args.get("tags"),
        since=since_dt,
        until=until_dt,
        # Stage 1 delete (F2): agent-facing export NEVER ships deleted
        # content — the default keeps tombstoned rows out of the payload.
        include_tombstoned=False,
    )

    # ── Encryption: passphrase from env, never from args ───────────────────
    encrypt = bool(args.get("encrypt", False))
    passphrase: str | None = None
    if encrypt:
        passphrase = os.environ.get("VESMA_EXPORT_PASSPHRASE")
        if not passphrase:
            return {
                "error": (
                    "encrypt=true but VESMA_EXPORT_PASSPHRASE environment "
                    "variable is not set or empty. Set it before calling "
                    "vesma_export — the passphrase value must never appear "
                    "in tool arguments."
                )
            }

    try:
        # W3 (ADR-0050 §5): export is a READ surface — without the aperture a
        # harness would download the whole store around cross_read. Off-plane
        # (identity=None) no filter is passed and the export is byte-identical.
        cross_read_row_filter = None
        export_identity = current_identity()
        if export_identity is not None:
            export_mode = mgr.settings.mcp.namespace.cross_read

            def _cross_read_visible_row(mem: Any) -> bool:
                return cross_read_visible(
                    record_owner(mem.tags), str(mem.status), export_identity, export_mode
                )

            cross_read_row_filter = _cross_read_visible_row
        result = run_export(
            mgr,
            fmt=fmt,
            output=output_path,
            compress=compress,
            encrypt=encrypt,
            passphrase=passphrase,
            filt=filt,
            row_filter=cross_read_row_filter,
        )
    except Exception as exc:  # surface a clean error to the caller
        return {"error": _sanitize_detail(f"Export failed: {exc}")}

    return {
        "path": str(result.path),
        "memory_count": result.memory_count,
        "format": result.format.value,
        "compress": result.compress.value,
        "encrypted": result.encrypted,
        "bytes": result.bytes_written,
        "warnings": list(result.warnings),
    }


def _import_namespace_prescan(
    mgr: Any,
    source_path: Path,
    identity: McpIdentity,
    passphrase: str | None,
    *,
    overwrite: bool,
) -> None:
    """ADR-0050 W3 pre-scan: every imported row's tags pass the mint gate
    BEFORE anything is written.

    An export file is client-supplied data — rows arrive with their tags
    verbatim, so a foreign ``agent:<slug>`` tag would mint a foreign
    namespace wholesale, around the create-path enforcement (the same
    CWE-346 class the import canon-stamp strip already owns for
    metadata). The unwrap chain mirrors ``run_import`` exactly (same
    helpers, same compress/encrypt detection); any unwrap/parse failure
    falls through SILENTLY — the real import then produces its canonical
    error (encrypted-without-passphrase, invalid JSON, …) instead of this
    scan preempting it with a different message. A SQLite snapshot under
    identity is refused outright: it is a whole-store image the row scan
    cannot inspect (its export twin is already operator-only).

    F-1 (cascade review, wave W3): with ``overwrite=True`` every id the
    import would REPLACE is additionally ownership-checked against the
    live store — a foreign-owned row must never be wiped by an import
    the identity does not own.
    """
    from vesma.cli.export import (
        CompressMode,
        detect_sqlite_snapshot,
        is_encrypted,
        parse_json_export,
    )
    from vesma.cli.import_ import _unwrap_payload

    raw = source_path.read_bytes()
    encrypted = is_encrypted(raw)
    if not encrypted and detect_sqlite_snapshot(raw):
        raise NamespaceViolationError(
            "vesma_import: a SQLite snapshot is a whole-store image — the "
            "namespace pre-scan cannot inspect it row-by-row; agent-facing "
            "imports must be JSON exports (enforced agent:<slug>, ADR-0050 §4)"
        )
    try:
        compress: CompressMode | None = None
        if not encrypted:
            compress = CompressMode.GZIP if raw[:2] == b"\x1f\x8b" else CompressMode.NONE
        payload_bytes = _unwrap_payload(
            raw, compress=compress, encrypted=encrypted, passphrase=passphrase
        )
        payload = parse_json_export(payload_bytes)
    except Exception:
        # Malformed / undecryptable: run_import owns the canonical error.
        return
    for idx, row in enumerate(payload.get("memories", [])):
        tags = row.get("tags") if isinstance(row, dict) else None
        if not tags:
            continue
        try:
            enforce_agent_tags(list(tags), identity)
        except NamespaceViolationError as exc:
            # Intentional DOWN-grade to the base class: import is a bulk
            # RESTORE surface, not an authoring one — the specialist
            # parameter hint would mislead here (the caller cannot fix a
            # foreign-authored archive by passing specialist=), so the
            # render keeps the plain violation text.
            raise NamespaceViolationError(f"vesma_import: row {idx}: {exc}") from exc

    # F-1 (cascade review, wave W3): merge+overwrite REPLACES an existing
    # row by id WHOLESALE — the incoming-tags scan above would let a
    # foreign-owned row be silently wiped (data-loss class). Every id the
    # import would overwrite must belong to the request identity; an id
    # that does not exist (or is not being overwritten) keeps the
    # import's own merge/skip contract. Owner read at STORE level with
    # tombstones included: a tombstoned id still occupies its slot.
    if overwrite:
        for row in payload.get("memories", []):
            row_id = row.get("id") if isinstance(row, dict) else None
            if not isinstance(row_id, str) or not row_id:
                continue
            existing = mgr.sqlite.get(row_id, include_tombstoned=True)
            if existing is not None:
                assert_rows_owned([existing], identity, action="vesma_import:overwrite")


def _handle_import(mgr: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Dispatch helper for the ``vesma_import`` tool."""
    from vesma.cli.import_ import ImportMode, run_import

    source_path_str = args.get("source_path")
    if not source_path_str or not isinstance(source_path_str, str):
        return {"error": "source_path is required and must be a string"}
    source_path = Path(source_path_str)
    if not source_path.is_absolute():
        return {"error": f"source_path must be absolute, got: {source_path}"}

    mode = args.get("mode", "merge")
    if mode not in (ImportMode.MERGE, ImportMode.RESTORE):
        return {"error": f"Invalid mode '{mode}': must be 'merge' or 'restore'"}

    confirm = bool(args.get("confirm", False))
    # Hard gate: restore is destructive — refuse without explicit confirmation.
    if mode == ImportMode.RESTORE and not confirm:
        return {
            "error": (
                "Restore mode wipes all existing memories, vectors, and projects. "
                "Set confirm=true to acknowledge this and proceed."
            )
        }

    passphrase_env = args.get("passphrase_env")
    passphrase: str | None = None
    if passphrase_env:
        if not isinstance(passphrase_env, str) or not passphrase_env.isidentifier():
            return {
                "error": (
                    f"passphrase_env must be a valid environment variable name, "
                    f"got: {passphrase_env!r}"
                )
            }
        passphrase = os.environ.get(passphrase_env)
        if passphrase is None:
            return {
                "error": (
                    f"Environment variable {passphrase_env!r} (named by "
                    f"passphrase_env) is not set. The decryption passphrase "
                    f"must live in the environment, never in the tool arguments."
                )
            }

    # W3 (ADR-0050 §4): the per-row mint gate — under identity, imported
    # rows carrying a foreign agent:<slug> tag are refused BEFORE any
    # write; F-1 adds the overwrite-ownership leg (cascade review).
    # Off-plane the import behaves exactly as before.
    import_identity = current_identity()
    if import_identity is not None:
        _import_namespace_prescan(
            mgr,
            source_path,
            import_identity,
            passphrase,
            overwrite=bool(args.get("overwrite", False)),
        )

    try:
        result = run_import(
            mgr,
            source_path,
            mode=mode,
            overwrite=bool(args.get("overwrite", False)),
            confirm=confirm,
            dry_run=bool(args.get("dry_run", False)),
            passphrase=passphrase,
        )
    except Exception as exc:  # surface a clean error to the caller
        return {"error": _sanitize_detail(f"Import failed: {exc}")}

    return {
        "mode": result.mode,
        "dry_run": result.dry_run,
        "imported": result.imported,
        "skipped": result.skipped,
        "updated": result.updated,
        "errors": list(result.errors),
        "warnings": list(result.warnings),
        "format_version": result.format_version,
        # 6.0.0: mirrors the renamed export-schema field (was
        # ``mnemos_version``); the importer still reads the legacy key.
        "vesma_version": result.vesma_version,
    }


def _parse_iso_arg(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp argument into an aware datetime.

    Returns ``None`` on a parse failure so the caller can emit a clean
    error instead of raising inside the dispatch path.
    """
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _bulk_tag_affected_rows(mgr: Any, action: str, args: dict[str, Any]) -> list[Any]:
    """The rows a bulk tag operation WOULD mutate (ADR-0050 W3 ownership gate).

    Mirrors the manager's own scan scope (paged ``sqlite.list_all`` with
    the same project/agent filter, page 500) and its mutation predicates:
    ``add`` appends to every row missing at least one target tag;
    ``remove`` drops exact (or wildcard-prefix) matches; ``rename``
    rewrites tags under ``from_prefix`` honoring the subtype whitelist,
    the byte-stable ``no-federate`` skip and the invalid-subtype skip —
    the same rules as ``MemoryManager.tags_rename`` (pinned by tests).
    Used ONLY to decide row ownership BEFORE the manager runs; a row that
    matches but would not actually change is still gated (fail-closed —
    the gate errs toward refusing, never toward letting a foreign mutation
    through).
    """
    from vesma.models import NO_FEDERATE_TAG, VESMA_TAG_SUBTYPES

    project = args.get("project")
    agent = args.get("agent")
    page_size = 500
    offset = 0
    affected: list[Any] = []

    if action == "remove":
        matchers = [t for t in args.get("tags", []) if t]
        wildcard = bool(args.get("wildcard", False))

        def _is_match(tag: str) -> bool:
            if wildcard:
                return any(tag.startswith(m) for m in matchers)
            return tag in matchers

    if action == "rename":
        from_prefix: str = args["from_prefix"]
        to_prefix: str = args["to_prefix"]
        subtype_filter: set[str] | None = set(args["subtypes"]) if args.get("subtypes") else None
        invalid_to_legacy = bool(args.get("invalid_subtypes_to_legacy", False))

        def _renames(tag: str) -> bool:
            if not tag.startswith(from_prefix):
                return False
            subtype = tag[len(from_prefix) :]
            if subtype_filter is not None and subtype not in subtype_filter:
                return False
            if subtype == "no-federate" and to_prefix + subtype != NO_FEDERATE_TAG:
                return False  # byte-stable trust marker: never renamed
            if subtype in VESMA_TAG_SUBTYPES:
                target = to_prefix + subtype
            elif invalid_to_legacy:
                target = to_prefix + "legacy"
            else:
                return False  # invalid subtype: skipped, counted in the report
            return target != tag

    while True:
        batch = mgr.sqlite.list_all(limit=page_size, offset=offset, project=project, agent=agent)
        if not batch:
            break
        offset += len(batch)
        for mem in batch:
            if action == "add":
                to_add = [t for t in args.get("tags", []) if t]
                if any(t not in mem.tags for t in to_add):
                    affected.append(mem)
            elif action == "remove":
                if matchers and any(_is_match(t) for t in mem.tags):
                    affected.append(mem)
            else:  # rename
                if any(_renames(t) for t in mem.tags):
                    affected.append(mem)
    return affected


async def _dispatch(name: str, args: dict[str, Any]) -> Any:
    # Cascade D2-5: an unknown name refuses BEFORE the dispatch body and
    # the codegraph auto-index hint (the per-call amplification knob — a
    # hostile /mcp client spamming bogus names would otherwise enqueue
    # index jobs keyed on its own "project"; the one-time manager
    # construction still happens in the wrapper above and is unavoidable
    # there, cascade K3-4). Fail-open guard: an EMPTY allowlist (a
    # list_tools failure — the failure is NOT memoized, cascade S3-1, so
    # the next call retries) skips the early check entirely so a registry
    # hiccup can never brick the whole tool surface. The backstop
    # fall-through at the tail still refuses with the same body.
    known = await _known_tool_names()
    if known and name not in known:
        return f"❌ Unknown tool: {_sanitize_echo(name)}"
    mgr = get_manager()
    settings = mgr.settings
    # ADR-0050 W3 — the request identity (ADR-0050 §4): set by the /mcp
    # gate around handle_request, None on every other plane (stdio, CLI,
    # embedded store). Every namespace behavior below keys on it; None
    # keeps each surface byte-identical to its pre-W3 contract.
    identity: McpIdentity | None = current_identity()
    # PG-0.5: the native auto-index hint rides every dispatch of a
    # MANIFEST-KNOWN tool (cascade S4-1: on the fail-open empty-allowlist
    # window the hint is skipped too — a hostile unknown-name flood must
    # not enqueue index jobs keyed on the caller's "project").
    if known:
        _emit_codegraph_hint(mgr, args)

    # ── vesma_add ──────────────────────────────────────────────────────────
    if name == "vesma_add":
        raw_tags: list[str] = args.get("tags", [])
        # Enforce / patch TagContract
        tags = validate_tag_contract(
            raw_tags,
            strict=settings.vesma.strict_tag_contract,
        )
        # W3 (ADR-0050 §4): on /mcp a client-authored agent:<slug> tag
        # must be the request's own identity — a foreign mint is a loud
        # typed refusal (the mint-protection class extended to the
        # ownership tag). Non-agent tags are untouched.
        tags = enforce_agent_tags(tags, identity)
        # Specialist attribution (ADR-0050 addendum, layer 2): the
        # OPTIONAL executor-role channel. The server validates the bare
        # slug and mints specialist:<slug> itself — the client never
        # threads the tag through `tags`. Pure attribution: it joins the
        # enforced agent:<slug> (layer 1 untouched), participates in no
        # ownership decision, and an invalid/reserved value fails loud.
        specialist_tag = mint_specialist_tag(args.get("specialist"))
        if specialist_tag is not None:
            tags = [*tags, specialist_tag]
        # Derive denormalised fields from validated tags
        project = next((t[len("project:") :] for t in tags if t.startswith("project:")), "")
        agent = next((t[len("agent:") :] for t in tags if t.startswith("agent:")), "")

        data = MemoryCreate(
            content=args["content"],
            title=args.get("title"),
            tags=tags,
            source=MemorySource.MCP,
            memory_type=MemoryType(args.get("memory_type", "note")),
            filter_profile=args.get("filter_profile"),
        )
        memory = mgr.add(data, project=project, agent=agent)
        # M10: report whether auto-filter ran and which profile was applied.
        # mgr.add() runs apply_context_filter internally when auto_filter is
        # enabled and reloads the memory, so filter_profile is populated on
        # success. On failure (non-fatal) filter_profile stays None.
        filtered = bool(
            settings.vesma.auto_filter and memory.content and memory.filter_profile is not None
        )
        result = {
            "id": memory.id,
            "title": memory.auto_title(),
            "status": memory.status,
            "filtered": filtered,
            "filter_profile": memory.filter_profile,
        }
        _suffix = _steering_suffix(args, settings)
        if _suffix:
            result["_output_style_hint"] = _suffix
        return result

    # ── vesma_search ───────────────────────────────────────────────────────
    if name == "vesma_search":
        status_str = args.get("status")
        status: MemoryStatus | None = None
        if status_str:
            try:
                status = MemoryStatus(status_str)
            except ValueError:
                valid = ", ".join(s.value for s in MemoryStatus)
                # Cascade S2-2: the caller-supplied status string is echoed
                # into a refusal body — sanitize it against control-char /
                # ANSI injection (CWE-150) like the unknown-tool echo.
                return (
                    f"❌ Invalid status '{_sanitize_echo(str(status_str))}'. Valid values: {valid}"
                )
        results = mgr.search(
            query=args["query"],
            tags=args.get("tags"),
            project=args.get("project"),
            task=args.get("task"),
            limit=args.get("limit", 10),
            include_raw=args.get("include_raw", False),
            status=status,
            refined_only=args.get("refined_only", False),
        )
        # W3 (ADR-0050 §5): on /mcp, foreign (not-this-identity) records
        # are filtered BEFORE issuance — published_only serves foreign
        # rows in their published projection only, own_only none. Own
        # rows are always served in full. Dispatch-level post-filter:
        # the SQLite read path is shared with the local surfaces, which
        # stay byte-identical. A post-filter may under-fill the requested
        # limit (the same accepted trade-off as the quarantine filter).
        if identity is not None:
            results = [
                r
                for r in results
                if cross_read_visible(
                    record_owner(r.memory.tags),
                    str(r.memory.status),
                    identity,
                    settings.mcp.namespace.cross_read,
                )
            ]
        # ADR-0018 P1-b (M1 + review F1/F3): scan-at-issuance — BOTH echoed
        # strings (content and title; auto_title() derives from raw content)
        # are scanned/redacted per item; refuse mode drops the item
        # entirely (fail-closed); the drop log carries the memory id.
        _search_results = []
        for r in results:
            scan = mgr.scan_issuance_item(
                r.memory.effective_content(),
                title=r.memory.auto_title(),
                context=f"mcp:vesma_search:{r.memory.id}",
            )
            if scan.refused:
                continue
            item = {
                "id": r.memory.id,
                "title": scan.title,
                "content": scan.content,
                "tags": r.memory.tags,
                "score": r.score,
                "search_type": r.search_type,
                "status": r.memory.status,
                "redactions": scan.redactions,
            }
            if scan.redactions:
                item["redacted_patterns"] = scan.redacted_patterns
            _search_results.append(item)
        _suffix = _steering_suffix(args, settings)
        if _suffix:
            return {"results": _search_results, "_output_style_hint": _suffix}
        return _search_results

    # ── vesma_agent_recall (M3) ────────────────────────────────────────────
    if name == "vesma_agent_recall":
        recall_query = AgentRecallQuery(
            agent=args["agent"],
            project=args.get("project"),
            query=args.get("query"),
            task=args.get("task"),
            limit=args.get("limit", 20),
        )
        results = mgr.agent_recall(recall_query)
        # W3 (ADR-0050 §5): the same cross-read aperture as vesma_search —
        # agent_recall can otherwise address ANY agent's rows by slug, so
        # on /mcp the foreign rows obey mcp.namespace.cross_read.
        if identity is not None:
            results = [
                r
                for r in results
                if cross_read_visible(
                    record_owner(r.memory.tags),
                    str(r.memory.status),
                    identity,
                    settings.mcp.namespace.cross_read,
                )
            ]
        # ADR-0018 P1-b (M1 + review F1/F3): scan-at-issuance on BOTH echoed
        # strings (content and title) — same policy as vesma_search.
        recalled = []
        for r in results:
            scan = mgr.scan_issuance_item(
                r.memory.effective_content(),
                title=r.memory.auto_title(),
                context=f"mcp:vesma_agent_recall:{r.memory.id}",
            )
            if scan.refused:
                continue
            item = {
                "id": r.memory.id,
                "title": scan.title,
                "content": scan.content,
                "tags": r.memory.tags,
                "created_at": r.memory.created_at.isoformat(),
                "status": r.memory.status,
                "redactions": scan.redactions,
            }
            if scan.redactions:
                item["redacted_patterns"] = scan.redacted_patterns
            recalled.append(item)
        return recalled

    # ── vesma_save_context ─────────────────────────────────────────────────
    if name == "vesma_save_context":
        project = args.get("project") or _detect_project()
        # W3 (ADR-0050 §4), loosened by W2 (archcom 149def1f, "strict on
        # writes, lax on reads/attribution"): the checkpoint channel's
        # owner argument used to be a loud-typed refusal on a foreign
        # claim (the audit's 209-refusal class — a harness passing its
        # specialist role as agent=). Lax now: on a mismatch the checkpoint
        # is attributed to the REQUEST IDENTITY (ownership never widens —
        # the declared value can only travel the specialist: attribution
        # path below, never become the agent: owner), and BOTH names ride
        # the audit trail (the save boundary mints the
        # checkpoint_agent_declared stamp). An omitted argument still
        # defaults to the identity (never the legacy "user" — under
        # isolation that would orphan the harness's checkpoints into a
        # namespace it cannot read back). Off-plane (identity=None) the
        # argument passes through untouched — pre-W2 behavior. The
        # session→agent binding check is a SEPARATE class and stays a
        # refusal (SessionAgentMismatchError, unchanged below).
        sc_declared = args.get("agent")
        if sc_declared is not None and not isinstance(sc_declared, str):
            return {"error": "agent must be a string when provided"}
        checkpoint_agent, sc_declared_role = lax_identity_agent_arg(sc_declared, identity)
        checkpoint_agent = resolve_identity_agent(checkpoint_agent, identity)
        # Specialist attribution (ADR-0050 addendum + W2): the explicit
        # specialist parameter wins; on an identity substitution with no
        # explicit one, the DECLARED name is the role the harness meant —
        # route it through the same save-boundary mint. The mint is
        # validated first here so an invalid declared slug degrades to a
        # logged skip (this is a lax surface: a junk declared value must
        # not re-create the refusal class), never a hard error.
        sc_specialist = args.get("specialist")
        if sc_declared_role is not None and sc_specialist is None:
            try:
                mint_specialist_tag(sc_declared_role)
                sc_specialist = sc_declared_role
            except ValueError as exc:
                logger.warning(
                    "vesma_save_context: declared agent %r is not a valid "
                    "specialist slug (%s) — attribution skipped, checkpoint "
                    "still saved under the token identity",
                    sc_declared_role,
                    exc,
                )
        fields = {f: args.get(f) for f in CHECKPOINT_FIELDS}
        # canon v1.0.0: ``language`` is the per-call override of the
        # configured checkpoint body language (None → config default).
        # An invalid language (outside the canon enum) raises ValueError
        # in save_checkpoint — the SAME channel the identity/trivial-
        # reject ValueErrors already surface through (the dispatch-level
        # "❌ Error: ..." mapping, pre-W2 contract; do not intercept it
        # here or the SessionAgentMismatchError contract changes).
        memory, duplicate = mgr.save_checkpoint(
            fields,
            project=project,
            agent=checkpoint_agent,
            session=args.get("session"),
            task=args.get("task"),
            # Specialist attribution (ADR-0050 addendum, layer 2): the
            # save boundary validates the bare slug and mints the
            # specialist:<slug> tag next to the task tag. Attribution
            # only — the checkpoint's ownership stays agent:<slug>.
            # W2: an explicit specialist parameter wins; on a lax
            # identity substitution the declared name arrives here
            # pre-validated (the mint check above logged-and-skipped the
            # invalid ones).
            specialist=sc_specialist,
            # W2 audit trail (archcom 149def1f): BOTH names survive —
            # the declared value (None when no substitution happened)
            # rides its own server-minted stamp next to
            # checkpoint_agent (the token identity).
            declared_agent=sc_declared_role,
            # cascade QA P3-4 twin parity: REST /context/save stamps
            # SESSION_CONTEXT; the MCP twin now does the same (was the
            # NOTE default). Dedup is unaffected (hash = fields + agent
            # + project, no memory_type).
            memory_type=MemoryType.SESSION_CONTEXT,
            language=args.get("language"),
        )
        _track_call(is_save=True)
        instructions = _auto_collect_instructions(project) if _auto_collect_state["enabled"] else ""
        if duplicate:
            return (
                f"✅ Duplicate checkpoint (id={memory.id}, duplicate=true) — "
                f"identical checkpoint already stored, nothing new created.{instructions}"
            )
        return f"✅ Context saved (id={memory.id}).{instructions}"

    # ── vesma_recall_context ───────────────────────────────────────────────
    if name == "vesma_recall_context":
        project = args.get("project") or _detect_project()
        # Ф2 (epic #308): ValueError from the task boundary (unsalvageable
        # slug / prefix-carrying value) rides the SAME generic exception
        # path as every other manager boundary error on this surface —
        # the "❌ Error: ..." mapping below (the dispatch wrapper); do
        # not intercept it or the surface gains a second error contract.
        memories = mgr.recall_context(
            project=project, query=args.get("query"), task=args.get("task"), limit=5
        )
        # W3 (ADR-0050 §5): the cross-read aperture before the render —
        # checkpoints mint their agent tag at the save boundary, so the
        # owner convention is uniform with the other read surfaces.
        if identity is not None:
            memories = [
                m
                for m in memories
                if cross_read_visible(
                    record_owner(m.tags),
                    str(m.status),
                    identity,
                    settings.mcp.namespace.cross_read,
                )
            ]
        if not memories:
            instructions = (
                _auto_collect_instructions(project) if _auto_collect_state["enabled"] else ""
            )
            return (
                f"No context found for project '{project}'. "
                f"Start by saving context with vesma_save_context.{instructions}"
                + _steering_suffix(args, settings)
            )
        out = [f"# Context for project '{project}'\n"]
        for m in memories:
            # ADR-0018 P1-b (M1 + review F3): scan-at-issuance on the echoed
            # content (this channel renders no titles); refuse mode drops
            # the memory's section, logged with the memory id.
            scan = mgr.scan_issuance(
                m.effective_content(),
                context=f"mcp:vesma_recall_context:{m.id}",
            )
            if scan.refused:
                continue
            out.append(f"---\n{scan.text}\n")
        instructions = _auto_collect_instructions(project) if _auto_collect_state["enabled"] else ""
        return "\n".join(out) + instructions + _steering_suffix(args, settings)

    # ── vesma_list_recent ──────────────────────────────────────────────────
    if name == "vesma_list_recent":
        memories = mgr.list_recent(
            limit=args.get("limit", 10),
            tags=args.get("tags"),
            project=args.get("project"),
            task=args.get("task"),
        )
        # W3 (ADR-0050 §5): the cross-read aperture before the issuance
        # scan (same under-fill trade-off as vesma_search).
        if identity is not None:
            memories = [
                m
                for m in memories
                if cross_read_visible(
                    record_owner(m.tags),
                    str(m.status),
                    identity,
                    settings.mcp.namespace.cross_read,
                )
            ]
        # ADR-0018 P1-b review (F1): this channel echoes titles
        # (auto_title() derives from raw content) and no content — the
        # title is scanned; refuse mode drops the row.
        listed = []
        for m in memories:
            scan = mgr.scan_issuance_item(
                None, title=m.auto_title(), context=f"mcp:vesma_list_recent:{m.id}"
            )
            if scan.refused:
                continue
            item = {
                "id": m.id,
                "title": scan.title,
                "tags": m.tags,
                "status": m.status,
                "created_at": m.created_at.isoformat(),
                "redactions": scan.redactions,
            }
            if scan.redactions:
                item["redacted_patterns"] = scan.redacted_patterns
            listed.append(item)
        return listed

    # ── vesma_list_tags ────────────────────────────────────────────────────
    if name == "vesma_list_tags":
        if identity is None:
            return mgr.list_tags()
        # W3 (ADR-0050 §5): the global counts cannot be post-filtered by
        # owner (the store aggregates them SQL-side over every row), so
        # on /mcp the counts are recomputed over the SAME records the
        # cross-read aperture would serve — own rows in full, foreign
        # rows per the mode. Paged through the EXISTING list_recent
        # accessor (quarantine rows invisible — consistent with every
        # other listing surface); the underlying order is stable, so the
        # page cursor never skips or double-counts a row.
        mode = settings.mcp.namespace.cross_read
        counts: dict[str, int] = {}
        page_size = 500
        offset = 0
        while True:
            page = mgr.list_recent(limit=page_size, offset=offset)
            for m in page:
                if not cross_read_visible(record_owner(m.tags), str(m.status), identity, mode):
                    continue
                for tag in m.tags:
                    counts[tag] = counts.get(tag, 0) + 1
            if len(page) < page_size:
                return counts
            offset += page_size

    # ── vesma_tags (grouped: rename/remove/add) — pilot (vesma #97) ───────
    # Also serves as the backing dispatch for the legacy vesma_tags_rename
    # tool (non-breaking alias). When the LLM calls vesma_tags_rename we
    # inject action="rename" and fall through to the same handler.
    if name in ("vesma_tags", "vesma_tags_rename"):
        action = args.get("action")
        if name == "vesma_tags_rename":
            # Alias: legacy rename tool routes to the grouped rename path.
            # Force action='rename' AFTER merging args so a stray ``action``
            # key in a legacy rename call cannot leak through to the dispatcher.
            args = dict(args)
            args["action"] = "rename"
            action = "rename"
        if action == "rename":
            if not args.get("from_prefix") or not args.get("to_prefix"):
                return {
                    "error": "action='rename' requires 'from_prefix' and 'to_prefix' "
                    "(both must end with ':', e.g. 'gcw:' -> 'vesma:')"
                }
            # W3 (ADR-0050 §4): a bulk rename spans every row in scope —
            # foreign ones included. FROM/TO the agent: namespace is refused
            # ENTIRELY on /mcp (mass-rewrite / mass-mint of the ownership
            # namespace); other prefixes run only when every row they would
            # mutate belongs to the request identity.
            if identity is not None:
                enforce_bulk_rename_prefixes(args["from_prefix"], args["to_prefix"], identity)
                if args["from_prefix"].endswith(":") and args["to_prefix"].endswith(":"):
                    assert_rows_owned(
                        _bulk_tag_affected_rows(mgr, "rename", args),
                        identity,
                        action="vesma_tags:rename",
                    )
            return mgr.tags_rename(
                from_prefix=args["from_prefix"],
                to_prefix=args["to_prefix"],
                subtypes=args.get("subtypes"),
                dry_run=args.get("dry_run", True),
                project=args.get("project"),
                agent=args.get("agent"),
                invalid_subtypes_to_legacy=args.get("invalid_subtypes_to_legacy", False),
            )
        if action == "remove":
            # W3 (ADR-0050 §4): removing a foreign agent: tag from a FOREIGN
            # row rips its ownership (the row turns unowned) — the row-
            # ownership gate refuses; on the identity's OWN rows full freedom
            # (you may repair your own namespace).
            if identity is not None:
                assert_rows_owned(
                    _bulk_tag_affected_rows(mgr, "remove", args),
                    identity,
                    action="vesma_tags:remove",
                )
            return mgr.tags_remove(
                tags=args.get("tags", []),
                wildcard=args.get("wildcard", False),
                dry_run=args.get("dry_run", True),
                project=args.get("project"),
                agent=args.get("agent"),
            )
        if action == "add":
            # W3 (ADR-0050 §4): TWO gates — the mint check on the tags being
            # introduced (a NEW foreign agent:* tag is refused outright) and
            # the row-ownership check (add spans every row in scope).
            if identity is not None:
                enforce_agent_tags([t for t in args.get("tags", []) if t], identity)
                assert_rows_owned(
                    _bulk_tag_affected_rows(mgr, "add", args),
                    identity,
                    action="vesma_tags:add",
                )
            return mgr.tags_add(
                tags=args.get("tags", []),
                dry_run=args.get("dry_run", True),
                project=args.get("project"),
                agent=args.get("agent"),
            )
        return {"error": f"unknown action {action!r}. Valid actions: 'rename', 'remove', 'add'"}

    # ── vesma_workflow (grouped: set/get/history) — vesma #96 ────────────
    # Thin wrapper over MemoryManager.workflow_set / workflow_get /
    # workflow_history. The state machine + 5 guardrails are enforced
    # server-side in the manager, so this dispatch only translates
    # ValueError (guardrail violation) into a clean error dict — mirroring
    # how vesma_tags surfaces validation problems.
    if name == "vesma_workflow":
        action = args.get("action")
        memory_id = args.get("memory_id")
        if not memory_id:
            return {"error": "memory_id is required (the target memory id)"}
        if action == "set":
            to = args.get("to")
            actor = args.get("actor")
            if not to:
                return {"error": "action='set' requires 'to' (target workflow status)"}
            if not actor:
                return {"error": "action='set' requires 'actor' (free-form actor id)"}
            # W3 (ADR-0050 §4): a workflow transition MUTATES the row —
            # foreign (and unowned: "" is not a wildcard, consistent with
            # cross_read) rows are refused. A memory that does not exist
            # (or is tombstoned) keeps the manager's not-found contract.
            if identity is not None:
                target_mem = mgr.get(memory_id)
                if target_mem is not None:
                    assert_rows_owned([target_mem], identity, action="vesma_workflow:set")
            try:
                return mgr.workflow_set(
                    memory_id,
                    to,
                    actor=actor,
                    reason=args.get("reason", ""),
                    force=bool(args.get("force", False)),
                )
            except ValueError as exc:
                # Guardrail / state-machine violation — surface verbatim.
                return {"error": str(exc)}
        if action == "get":
            # F-4 (cascade review, wave W3): read-BY-ID obeys the SAME
            # dispatch aperture as the list surfaces (own rows always;
            # foreign rows per cross_read) — foreign published ids already
            # surface in search under published_only, so hiding them by id
            # would be inconsistent. An INVISIBLE row answers the surface's
            # existing not-found shape (the same no-oracle contract the
            # tombstone leg already holds).
            if identity is not None:
                wf_target = mgr.get(memory_id)
                if wf_target is not None and not cross_read_visible(
                    record_owner(wf_target.tags),
                    str(wf_target.status),
                    identity,
                    settings.mcp.namespace.cross_read,
                ):
                    return {"error": f"memory {memory_id!r} not found"}
            result = mgr.workflow_get(memory_id)
            if result is None:
                return {"error": f"memory {memory_id!r} not found"}
            return result
        if action == "history":
            # F-4: same aperture as `get`; an invisible row answers the
            # surface's existing empty-history shape (no existence oracle).
            if identity is not None:
                wf_hist_target = mgr.get(memory_id)
                if wf_hist_target is not None and not cross_read_visible(
                    record_owner(wf_hist_target.tags),
                    str(wf_hist_target.status),
                    identity,
                    settings.mcp.namespace.cross_read,
                ):
                    return {"memory_id": memory_id, "history": []}
            return {
                "memory_id": memory_id,
                "history": mgr.workflow_history(memory_id, limit=int(args.get("limit", 50))),
            }
        return {"error": f"unknown action {action!r}. Valid actions: 'set', 'get', 'history'"}

    # ── vesma_stats ────────────────────────────────────────────────────────
    if name == "vesma_stats":
        return mgr.stats()
    # ── vesma_reprocess ─────────────────────────────────────────────────────
    if name == "vesma_reprocess":
        _project = args.get("project")
        _agent = args.get("agent")
        _limit = int(args.get("limit", 100))
        return mgr.run_pipeline(project=_project, agent=_agent, limit=_limit)
    # ── vesma_compress (P1-4 CCR) ───────────────────────────────────────────
    if name == "vesma_compress":
        # A2 issuer-ledger args: type-guarded at the boundary (the
        # vesma_context_rewrite pattern) so a malformed caller gets a
        # clean error dict instead of an AttributeError deep in the
        # manager's normalization.
        cp_agent = args.get("agent")
        cp_session = args.get("session")
        for label, value in (("agent", cp_agent), ("session", cp_session)):
            if value is not None and not isinstance(value, str):
                return {"error": f"{label} must be a string when provided"}
        # W3 (ADR-0050 §4): the CCR issuer ledger's agent is a provenance
        # mint — on /mcp an explicit foreign agent is refused loudly (the
        # issuer pair must be provable against the request identity).
        cp_agent = enforce_agent_arg(cp_agent, identity, surface="vesma_compress")
        return mgr.compress_content(
            args["text"],
            profile=args.get("profile"),
            project=args.get("project", "") or "",
            agent=cp_agent,
            session=cp_session,
        )
    # ── vesma_retrieve (P1-4 CCR) ───────────────────────────────────────────
    if name == "vesma_retrieve":
        # ADR-0018 P1-a: optional project scopes the cache lookup — a hash
        # cached under another project is reported as not found.
        # A2: marker metadata (original_chars/agent/session) + strict mode
        # run the marker-validation gate before any content is issued.
        # Boundary type guards (vesma_context_rewrite pattern).
        rt_agent = args.get("agent")
        rt_session = args.get("session")
        rt_chars = args.get("original_chars")
        for label, value in (("agent", rt_agent), ("session", rt_session)):
            if value is not None and not isinstance(value, str):
                return {"error": f"{label} must be a string when provided"}
        if rt_chars is not None and (not isinstance(rt_chars, int) or isinstance(rt_chars, bool)):
            return {"error": "original_chars must be an integer when provided"}
        # Review F3: no bool() coercion — the string "false" (or any
        # non-bool JSON value) is a boundary error, not a truthy opt-in.
        validate_marker_arg = args.get("validate_marker")
        if validate_marker_arg is not None and not isinstance(validate_marker_arg, bool):
            return {"error": "validate_marker must be a boolean when provided"}
        # F-2 (cascade review, wave W3): CCR markers ride published content
        # BY DESIGN, so a bare hash must not become a cross_read bypass —
        # under identity the cache row's issuer agent must BE the request
        # identity (same refusal class as the workflow gate: a typed
        # violation, not a silent not-found). An unknown hash / a project-
        # mismatched row falls through to retrieve_content's own found=False
        # contract; local calls (identity=None) are unchanged and the
        # validate_marker semantics stay untouched.
        if identity is not None:
            rt_cached = mgr.sqlite.ccr_get(args["hash"], project=args.get("project"), bump=False)
            rt_owner = (rt_cached.get("issuer_agent") or "") if rt_cached else ""
            if rt_cached is not None and rt_owner != identity.agent_id:
                rt_minter = rt_owner or "an unidentified (pre-A2) issuer"
                raise NamespaceViolationError(
                    f"vesma_retrieve: the cache entry for hash "
                    f"{str(args['hash'])[:12]}… was minted by {rt_minter!r}; this "
                    f"request is authenticated as agent {identity.agent_id!r} — "
                    f"redeeming another harness's CCR entries is refused "
                    f"(ADR-0050 §4/§5)"
                )
        rt_result = mgr.retrieve_content(
            args["hash"],
            query=args.get("query"),
            snippet_count=args.get("snippet_count"),
            project=args.get("project"),
            validate_marker=validate_marker_arg,
            original_chars=rt_chars,
            agent=rt_agent,
            session=rt_session,
        )
        # ADR-0053 B1.0 finding fix (slice B1.2): a REFUSED issuance
        # (secret detected under ccr.retrieve_refuse_on_secret, marker
        # validation, scanner error — every ``refused: true`` shape) is
        # not a clean 'ok' in the verb ledger: the flag routes the
        # ``call_tool`` shell onto the 'error' status. Task-context
        # scoped — concurrent MCP calls never see each other's flag.
        if isinstance(rt_result, dict) and rt_result.get("refused"):
            _RETRIEVE_REFUSED.set(True)
        return rt_result
    # ── vesma_filter (M10) ─────────────────────────────────────────────────
    if name == "vesma_filter":
        memory_id = args["memory_id"]
        filter_project_arg = args.get("project")
        if filter_project_arg is not None and not isinstance(filter_project_arg, str):
            return {"error": "project must be a string when provided"}
        # F-4 (cascade review, wave W3): re-filtering WRITES the filter
        # projection on the row (a mutating surface, not a read) — a
        # foreign/unowned row is refused under identity, exactly like the
        # workflow gate. A row that does not exist keeps the manager's
        # own not-found contract.
        if identity is not None:
            filter_target = mgr.get(memory_id)
            if filter_target is not None:
                assert_rows_owned([filter_target], identity, action="vesma_filter")
        # M1 (final review): the issuance twin — status gate (raw/archived
        # not filterable into context), optional caller-project scope, and
        # scan-at-issuance on the echoed clean_content (refuse mode drops
        # the content). apply_context_filter itself stays the maintenance
        # primitive (auto-filter on ingest, filter_all, CLI).
        result = mgr.issue_context_filter(
            memory_id,
            profile=args.get("profile"),
            budget=args.get("budget"),
            project=filter_project_arg,
            channel="mcp:vesma_filter",
        )
        if result.get("status") == "error":
            return result
        filter_item: dict[str, Any] = {
            "memory_id": memory_id,
            "profile": result["filter_profile"],
            "clean_content": result["clean_content"],
            "stats": result["stats"],
            "redactions": result["redactions"],
        }
        if result["redactions"]:
            filter_item["redacted_patterns"] = result["redacted_patterns"]
        return filter_item

    # ── vesma_ingest_url ───────────────────────────────────────────────────
    if name == "vesma_ingest_url":
        # Security: strip credentials from URL before storing (OWASP A02)
        import re as _re

        url = args["url"]
        url_clean = _re.sub(r"(https?://)([^@]*@)", r"\1", url)
        raw_tags = args.get("tags", [])
        tags = validate_tag_contract(
            raw_tags,
            strict=settings.vesma.strict_tag_contract,
        )
        # W3 (ADR-0050 §4): the enforced agent namespace, same as vesma_add.
        tags = enforce_agent_tags(tags, identity)
        # Specialist attribution (ADR-0050 addendum, layer 2) — same
        # mint-at-dispatch shape as vesma_add above.
        specialist_tag = mint_specialist_tag(args.get("specialist"))
        if specialist_tag is not None:
            tags = [*tags, specialist_tag]
        project = next((t[len("project:") :] for t in tags if t.startswith("project:")), "")
        agent = next((t[len("agent:") :] for t in tags if t.startswith("agent:")), "")
        memory = mgr.ingest_url(url_clean, tags=tags, project=project, agent=agent)
        # m2 (final review): auto_title() derives from the fetched page
        # content — the echoed title is scanned at issuance like every
        # other echoed string; refuse mode drops it (error shape, no echo).
        title_scan = mgr.scan_issuance_item(
            None, title=memory.auto_title(), context=f"mcp:vesma_ingest_url:{memory.id}"
        )
        if title_scan.refused:
            return {"error": f"issuance refused: {title_scan.reason}"}
        return {"id": memory.id, "title": title_scan.title, "url": url_clean}

    # ── vesma_ingest_document ──────────────────────────────────────────────
    if name == "vesma_ingest_document":
        # ADR-0027 Ф3 (epic #308): the DOCUMENT ingest — chunked,
        # born-quarantined, swept at completion. The single-URL
        # vesma_ingest_url above keeps its pre-Ф3 semantics untouched.
        raw_tags = args.get("tags", [])
        tags = validate_tag_contract(
            raw_tags,
            strict=settings.vesma.strict_tag_contract,
        )
        # W3 (ADR-0050 §4): the enforced agent namespace, same as vesma_add.
        tags = enforce_agent_tags(tags, identity)
        # Specialist attribution (ADR-0050 addendum, layer 2) — same
        # mint-at-dispatch shape as vesma_add above; every chunk of the
        # document inherits the specialist tag with the rest of the tags.
        specialist_tag = mint_specialist_tag(args.get("specialist"))
        if specialist_tag is not None:
            tags = [*tags, specialist_tag]
        project = next((t[len("project:") :] for t in tags if t.startswith("project:")), "")
        agent = next((t[len("agent:") :] for t in tags if t.startswith("agent:")), "")
        doc_id = str(args["doc_id"]).strip()
        if not doc_id:
            return {"error": "doc_id must be a non-empty string"}
        result = mgr.ingest_document(
            args["text"],
            doc_id=doc_id,
            title=args.get("title"),
            tags=tags,
            project=project,
            agent=agent,
            source_url=args.get("source_url"),
        )
        return {
            "doc_id": result.doc_id,
            "chunks_total": result.chunks_total,
            "released": result.released,
            "quarantined": result.quarantined,
            "chunk_ids": list(result.memory_ids),
            "reingest": result.reingest,
            "cache_version": result.cache_version,
            "truncated": result.truncated,
        }

    # ── vesma_watch_* (project-graph poll, ADR-0032 §3.2) ──────────────────
    if name == "vesma_watch_start":
        from vesma.codegraph.service import (
            GraphDisabledError,
            GraphToolError,
        )

        legacy = [key for key in ("paths", "scan", "include_rules") if key in args]
        if legacy:
            return {
                "error": "watch_start is the project-graph poll registrar (ADR-0032 §3.2): "
                "pass project_id and agent. The M8 vault-watcher form "
                "(paths=/scan=/include_rules=) was never implemented and the "
                "stub it targeted is gone.",
                "code": "bad-request",
            }
        project_id = _graph_req_str(args, "project_id")
        if project_id is None:
            return {
                "error": "project_id is required and must be a non-empty string",
                "code": "bad-request",
            }
        watch_agent = _graph_req_str(args, "agent")
        if watch_agent is None:
            return {
                "error": "agent is required and must be a non-empty string "
                "(PG7 per-agent attribution is a binding)",
                "code": "attribution-required",
            }
        watch_session = args.get("session")
        if watch_session is not None and not isinstance(watch_session, str):
            return {"error": "session must be a string when provided", "code": "bad-request"}
        try:
            return mgr.watch_start(project_id, agent=watch_agent.strip(), session=watch_session)
        except GraphToolError as exc:
            payload = {"error": str(exc)}
            payload["code"] = "disabled" if isinstance(exc, GraphDisabledError) else "bad-request"
            return payload

    if name == "vesma_watch_stop":
        project_id = args.get("project_id")
        if project_id is not None and not isinstance(project_id, str):
            return {"error": "project_id must be a string when provided", "code": "bad-request"}
        mgr.watch_stop(project_id.strip() if isinstance(project_id, str) else None)
        return "✅ Watch stopped."

    if name == "vesma_watch_status":
        return mgr.watch_status()

    # ── vesma_auto_collect_status (M7) ─────────────────────────────────────
    if name == "vesma_auto_collect_status":
        calls = _checkpoint_tracker["calls_since_save"]
        elapsed = (
            time.monotonic() - _checkpoint_tracker["last_save_ts"]
            if _checkpoint_tracker["last_save_ts"]
            else 0.0
        )
        return {
            "auto_collect_enabled": _auto_collect_state["enabled"],
            "signals": {
                "call_counter": {
                    "calls_since_save": calls,
                    "threshold": _remind_calls(),
                    "triggered": calls >= _remind_calls(),
                },
                "elapsed_secs": {
                    "value": int(elapsed),
                    "threshold": _remind_secs(),
                    "triggered": elapsed > _remind_secs() and calls > 0,
                },
                # M7 additional signals (context-size, summary-marker, reference-drop)
                # are populated by the client plugin when it supplies those signals.
                "context_size_heuristic": {"value": None, "note": "populated by client (M7)"},
                "summary_marker_detected": {"value": None, "note": "populated by client (M7)"},
                "reference_drop_heuristic": {"value": None, "note": "populated by client (M7)"},
            },
            "recommendation": (
                "save_checkpoint"
                if (calls >= _remind_calls() or (elapsed > _remind_secs() and calls > 0))
                else "ok"
            ),
            "next_reminder_in_calls": max(0, _remind_calls() - calls),
        }

    # ── vesma_align_prefix (P1-5 CacheAligner) ──────────────────────────────
    if name == "vesma_align_prefix":
        return mgr.align_prefix(args["text"], profile=args.get("profile"))

    # ── vesma_assemble_context (ADR-0017 D1, #125) ─────────────────────────
    if name == "vesma_assemble_context":
        # Locals are suffixed: `project` is already bound as `str` by the
        # save/recall handlers above in this long dispatch function.
        asm_session = args.get("session")
        asm_project = args.get("project")
        if not isinstance(asm_session, str) or not asm_session.strip():
            return {"error": "session is required and must be a non-empty string"}
        if not isinstance(asm_project, str) or not asm_project.strip():
            return {"error": "project is required and must be a non-empty string"}
        asm_file = args.get("file")
        if asm_file is not None and not isinstance(asm_file, str):
            # Review F3: without the guard a non-str file reaches the
            # pipeline and dies as a TypeError echoing caller input.
            return {"error": "file must be a string when provided"}
        asm_agent = args.get("agent")
        if asm_agent is not None and not isinstance(asm_agent, str):
            return {"error": "agent must be a string when provided"}
        # F-3 (cascade review, wave W3) loosened by W2 (archcom 149def1f,
        # "strict on writes, lax on reads/attribution"): the assemble agent
        # argument is ISSUER CONTEXT (it feeds the strict-mode CCR marker
        # expansion gate, ccr.validate_markers), not a fresh ownership
        # mint — a harness hardcoding its specialist role here used to be
        # refused (the audit's 209-refusal class). Lax: the request
        # identity wins and the declared value rides the result as
        # evidence. The CCR issuer gate inside the pipeline validates
        # against the EFFECTIVE identity, so the "who issued" semantics
        # never weakens. Strict surfaces (add/update/import tag mints,
        # compress/context_rewrite/hooks owner args) keep the loud
        # enforce_agent_arg refusal.
        asm_agent, asm_declared = lax_identity_agent_arg(asm_agent, identity)
        try:
            asm_result = mgr.assemble_context(
                session=asm_session,
                project=asm_project,
                file=asm_file,
                budget=int(args.get("budget", 2048)),
                mode=str(args.get("mode", "sync")),
                expand_ccr=bool(args.get("expand_ccr", False)),
                async_handle=args.get("async_handle"),
                agent=asm_agent,
            )
            # W2 evidence (archcom 149def1f): an identity substitution is
            # observable, never silent — one additive stats key, same
            # discipline as stats.repo_map / stats.tool_palette (the key
            # rides ONLY on the substitution path; no substitution keeps
            # the result shape byte-identical). asm_declared != None
            # implies identity is not None (the lax helper only
            # substitutes under an identity).
            if asm_declared is not None and identity is not None:
                asm_stats: dict[str, Any] = asm_result.setdefault("stats", {})
                asm_stats["identity_substitution"] = {
                    "declared": asm_declared,
                    "used": identity.agent_id,
                }
                logger.info(
                    "vesma_assemble_context: identity substitution declared=%r used=%r",
                    asm_declared,
                    identity.agent_id,
                )
            # Vitals collection boundary (ADR-0026 phase A): record AFTER
            # the result exists — the pipeline itself stays write-free.
            # Non-fatal by contract; a no-op when the plane is disabled.
            # Companion change of the usage-loop closure (wave 9): the
            # assemble row id is surfaced INTO the result as an additive
            # ``usage_report.metrics_id`` key so the harness can address
            # this very assembly later via vesma_usage_report. Runtime
            # data, not a schema column — born-final schema untouched.
            asm_metrics_id = mgr.record_assemble_vitals(asm_result)
            if asm_metrics_id is not None and "usage_report" not in asm_result:
                asm_result["usage_report"] = {"metrics_id": asm_metrics_id}
            return asm_result
        except ValueError as exc:
            # Boundary validation (mode/budget/async_handle incl. the
            # session-bound handle check) — surface a clean error dict
            # instead of the generic exception path.
            return {"error": str(exc)}

    # ── vesma_usage_report (phase C loop closure, wave 9) ──────────────────
    if name == "vesma_usage_report":
        # Boundary type guards (the vesma_assemble_context pattern:
        # locals-suffixed, clean error dicts). NO sink validation is
        # re-implemented or loosened here — these guards only keep
        # malformed MCP payloads from reaching the manager as opaque
        # junk; every hostile-input rule (id range, opaque single-line
        # ids, caps, strictly-bool flag, atomic FK refusal) lives in
        # MetricsStore.record_usage behind the non-fatal wrapper and
        # stays the single source of truth.
        ur_metrics_id = args.get("metrics_id")
        if not isinstance(ur_metrics_id, int) or isinstance(ur_metrics_id, bool):
            return {"error": "metrics_id must be an integer"}
        ur_touched = args.get("block_ids_touched")
        if not isinstance(ur_touched, list):
            return {"error": "block_ids_touched must be a list of opaque block ordinals"}
        ur_tokens_out = args.get("tokens_out")
        if ur_tokens_out is not None and (
            not isinstance(ur_tokens_out, int) or isinstance(ur_tokens_out, bool)
        ):
            return {"error": "tokens_out must be an integer when provided"}
        ur_wrong_tool = args.get("wrong_tool_flag", False)
        if not isinstance(ur_wrong_tool, bool):
            return {"error": "wrong_tool_flag must be a boolean when provided"}
        try:
            usage_id = mgr.record_usage_vitals(
                ur_metrics_id,
                block_ids_touched=ur_touched,
                tokens_out=ur_tokens_out,
                wrong_tool_flag=ur_wrong_tool,
            )
        except ValueError as exc:
            # belt-and-suspenders: the wrapper contract currently guarantees
            # ValueError never escapes (it catches everything down to the
            # sink); this surfaces a clean error dict if a future wrapper
            # change re-raises. The live refusal path is usage_id is None.
            return {"error": str(exc)}
        if usage_id is None:
            # The sink refused the whole write (unknown metrics_id,
            # non-conforming block ids, tokens cap, ...) — the refusal is
            # loud in the server log but the harness needs a
            # machine-readable verdict too; the loop closure must be
            # observable from the calling side. Detail stays in the log
            # (the sink already logged it); here: one honest line.
            return {
                "error": (
                    f"usage report refused — wrong shape or unknown metrics_id {ur_metrics_id}"
                )
            }
        return {"status": "recorded", "usage_id": usage_id}

    # ── vesma_context_rewrite (ADR-0018, #125 Wave 2) ──────────────────────
    if name == "vesma_context_rewrite":
        cr_content = args.get("content")
        cr_project = args.get("project")
        cr_agent = args.get("agent")
        if not isinstance(cr_content, str) or not cr_content.strip():
            return {"error": "content is required and must be a non-empty string"}
        if not isinstance(cr_project, str) or not cr_project.strip():
            return {"error": "project is required and must be a non-empty string"}
        if not isinstance(cr_agent, str) or not cr_agent.strip():
            return {"error": "agent is required and must be a non-empty string"}
        # W3 (ADR-0050 §4): the rewrite channel's owner argument is an
        # identity mint — on /mcp it must be the request identity (loud
        # refusal otherwise). Off-plane the argument passes through.
        cr_agent = enforce_agent_arg(cr_agent, identity, surface="vesma_context_rewrite")
        cr_session = args.get("session")
        cr_supersedes = args.get("supersedes")
        cr_diff = args.get("diff")
        optional_strs = (("session", cr_session), ("supersedes", cr_supersedes), ("diff", cr_diff))
        for label, value in optional_strs:
            if value is not None and (not isinstance(value, str) or not value.strip()):
                return {"error": f"{label} must be a non-empty string when provided"}
        try:
            return mgr.context_rewrite(
                content=cr_content,
                project=cr_project,
                agent=cr_agent,
                session=cr_session,
                supersedes=cr_supersedes,
                diff=cr_diff,
                include_marker=bool(args.get("include_marker", False)),
            )
        except ContextRewriteRateLimitError as exc:
            # W2 review F1: backpressure, not validation — a distinct,
            # machine-checkable flag so the harness can back off.
            return {"error": str(exc), "rate_limited": True}
        except ValueError as exc:
            # Boundary validation + size caps + tag-contract violations
            # (strict mode) + supersedes not found in project — clean
            # error dict, no trace echo.
            return {"error": str(exc)}

    # ── vesma_hooks (ADR-0017 D1 / ADR-0018 lifecycle hooks, #125 W3) ─────
    if name == "vesma_hooks":
        # Boundary type guards (vesma_context_rewrite pattern) so a
        # malformed caller gets a clean error dict instead of an
        # exception deep in the hooks. No bool() coercion — auto_compress
        # must be an actual bool, a truthy string is a boundary error.
        hk_action = args.get("action")
        if not isinstance(hk_action, str) or hk_action not in HOOK_ACTIONS:
            valid = ", ".join(HOOK_ACTIONS)
            return {"error": f"action must be one of: {valid}"}
        hk_session = args.get("session")
        if not isinstance(hk_session, str) or not hk_session.strip():
            return {"error": "session is required and must be a non-empty string"}
        hk_project = args.get("project")
        if not isinstance(hk_project, str) or not hk_project.strip():
            return {"error": "project is required and must be a non-empty string"}
        hk_agent = args.get("agent")
        if not isinstance(hk_agent, str) or not hk_agent.strip():
            return {"error": "agent is required and must be a non-empty string"}
        hk_optional_strs = (
            ("context_hint", args.get("context_hint")),
            ("file", args.get("file")),
            ("task", args.get("task")),
            ("tool_name", args.get("tool_name")),
            ("output_text", args.get("output_text")),
            ("profile", args.get("profile")),
        )
        for label, value in hk_optional_strs:
            if value is not None and not isinstance(value, str):
                return {"error": f"{label} must be a string when provided"}
        hk_budget = args.get("budget", 2048)
        if not isinstance(hk_budget, int) or isinstance(hk_budget, bool):
            return {"error": "budget must be an integer when provided"}
        hk_limit = args.get("limit", 5)
        if not isinstance(hk_limit, int) or isinstance(hk_limit, bool):
            return {"error": "limit must be an integer when provided"}
        hk_auto = args.get("auto_compress")
        if hk_auto is not None and not isinstance(hk_auto, bool):
            return {"error": "auto_compress must be a boolean when provided"}
        # ADR-0053 B1.2: the per-call compression budget (post_tool_call
        # only). No bool() coercion — a truthy string/bool is a boundary
        # error, same discipline as auto_compress.
        hk_deadline = args.get("deadline_ms")
        if hk_deadline is not None and (
            isinstance(hk_deadline, bool)
            or not isinstance(hk_deadline, (int, float))
            or hk_deadline < 0
        ):
            return {"error": "deadline_ms must be a non-negative number when provided"}
        # ADR-0035 W1: absent (None) resolves to the mode-linked default
        # inside the awareness-capable hooks (canary/on → compose);
        # an explicit boolean always wins. No bool() coercion — a truthy
        # string is a boundary error, same discipline as auto_compress.
        hk_awareness = args.get("include_awareness")
        if hk_awareness is not None and not isinstance(hk_awareness, bool):
            return {"error": "include_awareness must be a boolean when provided"}
        # session_start (R14.3 compact bridge): the harness SessionStart
        # envelope — optional strings, the hook is the validation
        # authority. Built into the event dict only when the action
        # targets session_start.
        hk_event_fields = (
            ("hook_event_name", args.get("hook_event_name")),
            ("source", args.get("source")),
            ("session_id", args.get("session_id")),
            ("cwd", args.get("cwd")),
            ("model", args.get("model")),
            ("timestamp", args.get("timestamp")),
        )
        hk_event: dict[str, Any] | None = None
        if hk_action == "session_start":
            for label, value in hk_event_fields:
                if value is not None and not isinstance(value, str):
                    return {"error": f"{label} must be a string when provided"}
            hk_event = {label: value for label, value in hk_event_fields if value is not None}
        # F-3 (cascade review, wave W3): the hooks agent argument is an
        # identity mint — under identity a foreign claim is refused loudly
        # (the guard above already guarantees a string, so the enforcement
        # can only return it back).
        hk_agent_enforced = enforce_agent_arg(hk_agent, identity, surface="vesma_hooks")
        if not isinstance(hk_agent_enforced, str):  # pragma: no cover - unreachable
            return {"error": "agent is required and must be a non-empty string"}
        hk_agent = hk_agent_enforced
        try:
            return dispatch_hook(
                mgr,
                action=hk_action,
                session=hk_session,
                project=hk_project,
                agent=hk_agent,
                context_hint=args.get("context_hint"),
                file=args.get("file"),
                budget=hk_budget,
                task=args.get("task"),
                limit=hk_limit,
                tool_name=args.get("tool_name"),
                output_text=args.get("output_text"),
                auto_compress=hk_auto,
                profile=args.get("profile"),
                include_awareness=hk_awareness,
                deadline_ms=hk_deadline,
                event=hk_event,
            )
        except ValueError as exc:
            # Boundary + per-hook validation — clean error dict.
            return {"error": str(exc)}

    # ── vesma_awareness (vesma #254, R3 — awareness pre-flight) ──────────
    if name == "vesma_awareness":
        return _handle_awareness(mgr, args)

    # ── vesma_ambient_brief (nhi-9/nhi-14 — situation brief) ─────────────
    if name == "vesma_ambient_brief":
        return _handle_ambient_brief(mgr, args)

    # ── vesma_export (#84 federation export) ──────────────────────────────
    if name == "vesma_export":
        return _handle_export(mgr, args)

    # ── vesma_import (#84 federation import) ──────────────────────────────
    if name == "vesma_import":
        return _handle_import(mgr, args)

    # ── project graph (ADR-0032 §3.3 — the 10 tools) ───────────────────────
    if name in _GRAPH_TOOLS:
        return _handle_graph(name, mgr, args)

    # ADR-0055 W2 defense-in-depth: this line is normally UNREACHABLE —
    # _dispatch's head refuses unknown names against the manifest
    # allowlist before any store work. It stays as the backstop if the
    # manifest and the dispatch map ever drift apart (the routing pin
    # guards a 17-name sample through _dispatch; EXPECTED_TOOL_COUNT
    # guards the manifest size). ADR-0055 W2 semantics: an unknown tool is
    # a SEMANTIC tool error, not a success with text — the ❌ prefix is
    # what _on_call_tool reads to set isError=True on the wire; without
    # it a nonexistent tool looked delivered and the resilience replay
    # counted it as accepted: the silent-loss class FOR THE ❌-RENDERED
    # REFUSAL FAMILY, which this return closes. One refusal family
    # deliberately stays OUTSIDE the convention: ALL in-tool arg-guard /
    # manager refusals returning {"error": ...} dicts (~77 sites across
    # the arg-guard tools AND the graph band) render success-shaped BY
    # CONTRACT — typed SDK clients RAISE on isError=True and harness
    # consumers parse the dict body; the isError flip is a recorded open
    # question (store escalation card 20280615, project:vesma,
    # 2026-12-14).
    # Pinned by the ADR-0055 W2 section of tests/test_mcp_sdk2_port.py.
    return f"❌ Unknown tool: {_sanitize_echo(name)}"


# ── project graph handlers (ADR-0032 PG-0 slice 4) ───────────────────────────
#
# The tools are thin MCP adapters over CodeGraphService (vesma.codegraph.
# service) — the policy layers (PG2 confinement, the §3.4 token contract,
# PG3 poisoning, PG4 issuance, PG7 attribution + audit) live in the service.
# Boundary guards here follow the vesma_hooks pattern: a malformed caller
# gets a clean error dict, never a traceback.

_GRAPH_TOOLS = frozenset(
    {
        "vesma_index_project",
        "vesma_project_graph_status",
        "vesma_search_graph",
        "vesma_trace_path",
        "vesma_get_file_outline",
        "vesma_get_code_snippet",
        "vesma_check_graph_coverage",
        "vesma_get_graph_schema",
        "vesma_list_graph_projects",
        "vesma_delete_graph_project",
        "vesma_register_project",
    }
)


def _graph_req_str(args: dict[str, Any], key: str) -> str | None:
    """A required non-empty string argument (None → boundary error)."""
    value = args.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _graph_req_int(args: dict[str, Any], key: str) -> int | None:
    """A required integer argument (None → boundary error)."""
    value = args.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _handle_graph(name: str, mgr: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Dispatch the project-graph tools (the ADR-0032 ten + #454
    ``vesma_register_project``) to CodeGraphService."""
    from vesma.codegraph.indexer import IndexLimitError
    from vesma.codegraph.service import (
        GraphAttributionError,
        GraphBudgetError,
        GraphConfinementError,
        GraphDisabledError,
        GraphToolError,
        get_graph_service,
    )

    agent = _graph_req_str(args, "agent")
    if agent is None:
        return {
            "error": "agent is required and must be a non-empty string "
            "(PG7 per-agent attribution is a binding)",
            "code": "attribution-required",
        }
    session = args.get("session")
    if session is not None and not isinstance(session, str):
        return {"error": "session must be a string when provided", "code": "bad-request"}

    def bad(key: str, kind: str) -> dict[str, Any]:
        return {"error": f"{key} is required and must be {kind}", "code": "bad-request"}

    common: dict[str, Any] = {"agent": agent.strip(), "session": session}
    try:
        if name == "vesma_index_project":
            incremental = args.get("incremental", True)
            if not isinstance(incremental, bool):
                return {"error": "incremental must be a boolean", "code": "bad-request"}
            project_id = _graph_req_str(args, "project_id")
            if project_id is None:
                return bad("project_id", "a non-empty string")
            return get_graph_service(mgr).index_project(
                project_id,
                incremental=incremental,
                reason=_optional_str(args.get("reason")),
                **common,
            )
        if name == "vesma_project_graph_status":
            project_id = _graph_req_str(args, "project_id")
            if project_id is None:
                return bad("project_id", "a non-empty string")
            return get_graph_service(mgr).status(project_id, **common)
        if name == "vesma_search_graph":
            project_id = _graph_req_str(args, "project_id")
            query = _graph_req_str(args, "query")
            if project_id is None or query is None:
                return bad("project_id, query", "non-empty strings")
            return get_graph_service(mgr).search_graph(
                project_id,
                query,
                kind=args.get("kind"),
                limit=args.get("limit", 50),
                cursor=args.get("cursor", 0),
                walk_cursor=args.get("walk_cursor", 0),
                max_output_tokens=args.get("max_output_tokens"),
                include_signature=bool(args.get("include_signature", False)),
                **common,
            )
        if name == "vesma_trace_path":
            project_id = _graph_req_str(args, "project_id")
            qname = _graph_req_str(args, "qname")
            if project_id is None or qname is None:
                return bad("project_id, qname", "non-empty strings")
            return get_graph_service(mgr).trace_path(
                project_id,
                qname,
                depth=args.get("depth", 2),
                max_output_tokens=args.get("max_output_tokens"),
                **common,
            )
        if name == "vesma_get_file_outline":
            project_id = _graph_req_str(args, "project_id")
            path = _graph_req_str(args, "path")
            if project_id is None or path is None:
                return bad("project_id, path", "non-empty strings")
            return get_graph_service(mgr).get_file_outline(
                project_id,
                path,
                cursor=args.get("cursor", 0),
                max_output_tokens=args.get("max_output_tokens"),
                **common,
            )
        if name == "vesma_get_code_snippet":
            project_id = _graph_req_str(args, "project_id")
            path = _graph_req_str(args, "path")
            start_line = _graph_req_int(args, "start_line")
            end_line = _graph_req_int(args, "end_line")
            if project_id is None or path is None or start_line is None or end_line is None:
                return bad("project_id, path, start_line, end_line", "strings / integers")
            return get_graph_service(mgr).get_code_snippet(
                project_id,
                path,
                start_line,
                end_line,
                max_output_tokens=args.get("max_output_tokens"),
                **common,
            )
        if name == "vesma_check_graph_coverage":
            project_id = _graph_req_str(args, "project_id")
            paths = args.get("paths")
            if (
                project_id is None
                or not isinstance(paths, list)
                or not all(isinstance(p, str) for p in paths)
            ):
                return bad("project_id, paths", "a string and a list of strings")
            return get_graph_service(mgr).check_coverage(project_id, paths, **common)
        if name == "vesma_get_graph_schema":
            return get_graph_service(mgr).get_graph_schema(args.get("project_id"), **common)
        if name == "vesma_list_graph_projects":
            return get_graph_service(mgr).list_graph_projects(**common)
        if name == "vesma_register_project":
            project_id = _graph_req_str(args, "project_id")
            root = _graph_req_str(args, "root")
            if project_id is None or root is None:
                return bad("project_id, root", "non-empty strings")
            return get_graph_service(mgr).register_project(project_id, root, **common)
        # name == "vesma_delete_graph_project"
        project_id = _graph_req_str(args, "project_id")
        if project_id is None:
            return bad("project_id", "a non-empty string")
        return get_graph_service(mgr).delete_graph_project(
            project_id,
            confirm=bool(args.get("confirm", False)),
            confirm_name=_optional_str(args.get("confirm_name")),
            reason=_optional_str(args.get("reason")),
            **common,
        )
    except GraphToolError as exc:
        payload = {"error": str(exc)}
        if isinstance(exc, GraphDisabledError):
            payload["code"] = "disabled"
        elif isinstance(exc, GraphAttributionError):
            payload["code"] = "attribution-required"
        elif isinstance(exc, GraphConfinementError):
            payload["code"] = "confinement-refused"
        elif isinstance(exc, GraphBudgetError):
            payload["code"] = "budget-refused"
        else:
            payload["code"] = "refused"
        return payload
    except IndexLimitError as exc:
        # PG7 fail-closed: the whole index refused, the previous graph
        # survives — surfaced as a clean refusal, not a traceback.
        return {"error": str(exc), "code": "limit-refused"}


def _optional_str(raw: Any) -> str | None:
    """Pass-through for optional string args (None when absent)."""
    return raw if isinstance(raw, str) and raw.strip() else None


# ── MCP SDK 2.x server wiring (#185) ───────────────────────────────────────────
#
# SDK 2.x registers handlers as constructor kwargs instead of decorators.
# The thin adapters below translate between the SDK request/response models
# and the plain callables above (`list_tools` / `call_tool`), which stay
# importable with their pre-port signatures.

_CTX_T = Any  # ServerRequestContext — untyped boundary, same as 1.x decorators


async def _on_list_tools(ctx: _CTX_T, params: PaginatedRequestParams | None) -> ListToolsResult:
    """SDK 2.x ``on_list_tools`` handler — wraps :func:`list_tools`."""
    tools = await list_tools()
    return ListToolsResult(tools=tools)


async def _on_call_tool(ctx: _CTX_T, params: CallToolRequestParams) -> CallToolResult:
    """SDK 2.x ``on_call_tool`` handler — wraps :func:`call_tool`.

    W4 cascade-review fix (F1, CRITICAL): a refusal rendered as the
    loud ``❌``-prefixed TextContent (the dispatch wrapper's
    NamespaceViolationError / TagContractError / generic-exception
    mapping, and the in-tool input-validation refusals) IS a semantic
    tool error by the MCP STANDARD — ``CallToolResult.isError=True``
    tells typed clients (and the resilience replay leg,
    ``mcp_front._core_answer_accepted``) that the call did NOT apply.
    Before this fix every refusal looked like a success on the wire:
    the degraded-mode replay counted refused rows as delivered and
    deleted the spool — the silent-loss class. One central rule here
    covers every transport (stdio + streamable HTTP share ``server``)
    and every ❌-rendering call site.
    """
    arguments = dict(params.arguments) if params.arguments else {}
    content: list[Any] = list(await call_tool(params.name, arguments))
    is_error = (
        bool(content) and isinstance(content[0], TextContent) and content[0].text.startswith("❌")
    )
    # The python attribute is ``is_error``; the SDK serializes it to the
    # wire key ``isError`` (the MCP protocol spelling) — what the replay
    # leg's ``core_answer_accepted`` reads.
    #
    # Error conventions on this surface (W2 scope note, cascade Q2-3/S2-5):
    # the ❌-prefixed TextContent is the isError=True channel. The SECOND
    # convention is mechanical, not a per-tool list: ALL in-tool arg-guard /
    # manager refusals returning {"error": ...} dicts (the arg-guard tools
    # AND the graph band) render success-shaped ON PURPOSE — typed SDK
    # clients raise on isError=True and harness consumers parse the dict
    # body. Known residual: a peer-authored row whose text begins with ❌
    # could flip the flag if any tool ever returns peer text as content[0]
    # (cascade SEC-2) — the structural fix (an out-of-band error channel)
    # is a recorded open question, not silently accepted.
    return CallToolResult(content=content, is_error=is_error)


server = Server(
    "vesma",
    version=__version__,
    on_list_tools=_on_list_tools,
    on_call_tool=_on_call_tool,
)


# ── Streamable HTTP leg (ADR-0050 W1) ─────────────────────────────────────────


def streamable_http_session_manager(*, json_response: bool = True, stateless: bool = True) -> Any:
    """Build an SDK 2.x streamable-HTTP session manager over the shared ``server``.

    ADR-0050 W1: the ``vesma serve`` API plane mounts ``/mcp`` in front of
    this manager and reuses THE SAME handler wiring (``on_list_tools`` /
    ``on_call_tool`` above) as the stdio leg — the tool surface is
    transport-independent. Lives in THIS module because the mcp SDK is
    imported only here (ADR-0023 isolation guard,
    ``tests/test_mcp_core_isolation.py``); the API plane calls this
    factory lazily from its lifespan.

    W1 contract (locked): ``json_response=True`` — plain JSON answers,
    curl-friendly, no SSE needed for request/response tools — and
    ``stateless=True`` — a fresh transport per request, no server-side
    session state, so EVERY request carries (and re-validates) its Bearer
    agent token and the future Ф2 component front inherits the same
    stateless shape. Keyword-only so a caller must opt out explicitly.
    """
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings

    return StreamableHTTPSessionManager(
        app=server,
        json_response=json_response,
        stateless=stateless,
        # Cascade hardening (security review of cce39cb, LOW #1): the SDK
        # silently DISABLES DNS-rebinding protection when security_settings
        # is None. Every auth'd caller is local (loopback bind), so pin the
        # allowed Hosts explicitly — an empty list would 421 everything,
        # and the SDK's ":*" patterns require an explicit port, so both the
        # bare and the ported spellings of each loopback name are listed.
        security_settings=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[
                "localhost",
                "localhost:*",
                "127.0.0.1",
                "127.0.0.1:*",
                "[::1]",
                "[::1]:*",
            ],
        ),
    )


# ── Entry point ────────────────────────────────────────────────────────────────


async def main() -> None:
    """Run the Vesma MCP server over stdio."""
    from vesma.logging_setup import setup_logging

    settings = load_settings()
    setup_logging(settings)
    # Start the background processor so raw entries are automatically
    # clustered → synthesized → quality-gated → published.
    mgr = get_manager()
    mgr.start_background_processor()
    # Start the background secrets scanner (Layer 2 defence-in-depth,
    # #89). No-op when ``scanner.enabled`` is False. Runs on its own
    # daemon thread so it never blocks the MCP stdio loop.
    from vesma.scanner_runtime import get_scanner

    scanner = get_scanner(mgr)
    scanner.start()
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        scanner.stop()
        mgr.stop_background_processor()


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
