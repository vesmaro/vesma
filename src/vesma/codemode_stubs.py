"""CodeMode wave 1 — deterministic TypeScript stub generation (spec §4.1/§5).

The registry mechanic (ratified variant C inside the A-core): the ~14
phase-1 read verbs are generated from the LIVE MCP tool schemas —
deterministic codegen, never an LLM step. Three artifacts live here:

* :func:`generate_stubs` — schemas → one TypeScript module (typed arg
  interfaces + one function per verb + the aggregate default export).
  Determinism is a TESTED property: same schemas in, byte-identical
  text out (sorted verbs, no clock, no environment);
* :data:`STUBS_TS` — the COMMITTED (pinned) generation output. The
  drift test regenerates from the live manifest and compares
  byte-for-byte: any schema/description drift forces a conscious
  re-pin (spec §5: «дрейф-тест стабов» — never cut);
* :data:`RUNNER_TS` — the static sandbox prelude: it owns the child
  side of the stdio protocol (frame I/O), redirects ``console.*`` to
  stderr so the protocol channel stays clean (§4.1: protocol strictly
  separated from code stdout), performs the hello handshake and runs
  the user module. Written to the throwaway scratch per run.

Security properties (pin-tested, §4.4):

* the delete class is PHYSICALLY not generated — the generator's verb
  universe is the closed READ set + the change-controlled MUTATION set
  (:data:`vesma.codemode.STUBBABLE_MUTATION_VERBS`, wave 2); no
  excluded verb (delete/watch/network-ingest/file-export/internal)
  can appear even if its schema exists in the manifest;
* mutation surfaces carry their sandbox-surface ARG DROPS
  (:data:`vesma.codemode.MUTATION_ARG_DROPS`) — e.g. ``vesma_workflow``
  is generated WITHOUT ``force`` (spec §4.2: «set БЕЗ force»); the
  bridge enforces the same drops on the wire, so the stub cut is the
  DX half, not the whole enforcement;
* no ``node:`` module is imported by the stubs or the runner — the
  node:zlib native-glue class (Check Point UAF transfer, cascade
  review A.3) is excluded by construction;
* the DX layer (search/describe API discovery helpers) is CUT — the
  ratified cut order §5 puts it first; signatures remain in the
  generated file and the docstring API reference only.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Any, Final
from typing import Protocol as _Protocol

from vesma.codemode import MUTATION_ARG_DROPS, STUBBABLE_MUTATION_VERBS, STUBBABLE_READ_VERBS

#: The phase-1 verb universe — the generator's CLOSED input set (the
#: allowlist twin; one source of truth in :mod:`vesma.codemode`).
PHASE1_VERBS: Final[tuple[str, ...]] = tuple(sorted(STUBBABLE_READ_VERBS))

#: The phase-2 mutation verbs (wave 2, change control §4.4 item 12 —
#: each surface's mini threat model lives in
#: :data:`vesma.codemode.MUTATION_THREAT_MODELS`).
PHASE2_VERBS: Final[tuple[str, ...]] = tuple(sorted(STUBBABLE_MUTATION_VERBS))

#: The full generated verb universe (sorted union; the bridge allowlist
#: is built from the same two constants in :mod:`vesma.codemode`).
ALL_STUB_VERBS: Final[tuple[str, ...]] = tuple(sorted((*PHASE1_VERBS, *PHASE2_VERBS)))


class _StubTool(_Protocol):
    """The slice of the MCP ``Tool`` the generator reads."""

    name: str
    description: str | None
    input_schema: dict[str, Any]  # the SDK's snake_case alias of inputSchema


def _camel(verb: str) -> str:
    """``vesma_get_file_outline`` -> ``getFileOutline`` (deterministic).

    The leading ``vesma_`` prefix is DROPPED for the aggregate keys -
    the sandbox API object is already named ``vesma``, so
    ``vesma.vesmaStats`` stutter would be pure noise; the exported
    function names keep the full verb (the bridge wire name).
    """
    parts = verb.split("_")
    if parts[0] == "vesma" and len(parts) > 1:
        parts = parts[1:]
    head = parts[0]
    tail = "".join(p[:1].upper() + p[1:] for p in parts[1:])
    return head + tail


def _interface_name(verb: str) -> str:
    return "".join(p[:1].upper() + p[1:] for p in verb.split("_")) + "Args"


def _ts_type(schema: dict[str, Any]) -> str:
    """One JSON-schema property → a TS type (conservative, total).

    Phase-1 schemas are flat (string/int/bool/array-of-string/enum);
    anything else degrades to ``unknown`` — never to ``any``, never to
    a guessed structure. Enum strings become union literals.
    """
    if "enum" in schema and isinstance(schema["enum"], list):
        literals = []
        for value in schema["enum"]:
            if isinstance(value, str):
                literals.append(f'"{value}"')
            else:
                literals.append(json_scalar_literal(value))
        return " | ".join(literals) if literals else "never"
    stype = schema.get("type")
    if stype == "string":
        return "string"
    if stype in ("integer", "number"):
        return "number"
    if stype == "boolean":
        return "boolean"
    if stype == "array":
        items = schema.get("items")
        if isinstance(items, dict):
            return f"ReadonlyArray<{_ts_type(items)}>"
        return "ReadonlyArray<unknown>"
    if stype == "object":
        return "Record<string, unknown>"
    return "unknown"


def json_scalar_literal(value: Any) -> str:
    """A JSON scalar as a TS literal (enum non-strings, rare)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return "unknown"


def _jsdoc(text: str | None, *, extra: list[str] | None = None) -> str:
    """Description → a safe single-line JSDoc block (no ``*/`` escapes)."""
    lines = []
    if text:
        clean = " ".join(text.split()).replace("*/", "* /")
        lines.append(clean)
    for item in extra or []:
        lines.append(" ".join(item.split()).replace("*/", "* /"))
    if not lines:
        return ""
    body = "\n".join(f" * {line}" for line in lines)
    return f"/**\n{body}\n */\n"


def _prop_doc(name: str, schema: dict[str, Any], required: set[str]) -> str:
    """One property block: JSDoc description line + the typed member.

    The description rides a ``/** … * /`` comment (valid TS in type
    position, unlike a prose tail AFTER the type); every member ends
    with ``;`` — the generated file must PARSE clean (the sandbox
    imports it verbatim).
    """
    opt = "" if name in required else "?"
    desc = schema.get("description")
    comment = ""
    if desc:
        clean = " ".join(str(desc).split()).replace("*/", "* /")
        comment = f"  /** {clean} */\n"
    return f"{comment}  {name}{opt}: {_ts_type(schema)};"


def _schema_view(tool: _StubTool) -> tuple[dict[str, Any], set[str], frozenset[str]]:
    """The (props, required, drops) slice for ONE verb's schema.

    The sandbox-surface arg drops (:data:`MUTATION_ARG_DROPS`) are
    applied HERE — the generated interface never carries a dropped
    arg, and a dropped name is removed from ``required`` too (it can
    only disappear from a truly optional position; a drop of a
    required arg would change the call contract and is refused by the
    wave-2 pin test).
    """
    schema = tool.input_schema or {}
    drops = MUTATION_ARG_DROPS.get(tool.name, frozenset())
    props: dict[str, Any] = {
        name: pschema
        for name, pschema in (schema.get("properties", {}) or {}).items()
        if name not in drops
    }
    required: set[str] = {name for name in (schema.get("required", []) or []) if name not in drops}
    if drops & set(schema.get("required", []) or []):
        raise ValueError(
            f"sandbox arg drop of a REQUIRED arg is not allowed: {tool.name} {sorted(drops)}"
        )
    return props, required, drops


def generate_stubs(tools: Sequence[_StubTool]) -> str:
    """Generate the TypeScript stubs module from the tool schemas.

    Deterministic: verbs sorted, properties in schema declaration
    order, no clock/randomness. The verb universe is the closed
    :data:`ALL_STUB_VERBS` set (phase-1 reads + the change-controlled
    phase-2 mutations) — schemas of any OTHER manifest verb are
    ignored by construction (the P0 delete-class pin).
    """
    by_name = {t.name: t for t in tools}
    lines: list[str] = []
    lines.append("// vesma CodeMode stubs — DETERMINISTIC codegen output, do not edit.")
    lines.append(
        f"// verbs: {len(ALL_STUB_VERBS)} "
        f"(phase 1 read: {len(PHASE1_VERBS)}, phase 2 mutations: {len(PHASE2_VERBS)}; "
        "spec 2026-12-01 §4.2)"
    )
    lines.append("// DX search/describe helpers: CUT (ratified cut order §5 item 1) —")
    lines.append("// signatures live in this file and the tool docstring reference only.")
    lines.append("// Security pins: delete class not generated; no node:* imports (zlib excluded);")
    lines.append("// mutation surfaces: arg drops applied (vesma_workflow without force);")
    lines.append("// every mutation verb carries a mini threat model (vesma.codemode).")
    lines.append("")
    lines.append("/** The host bridge client injected by the runner prelude. */")
    lines.append("export interface VesmaHost {")
    lines.append("  call(verb: string, args: Record<string, unknown>): Promise<string>;")
    lines.append("}")
    lines.append("")
    lines.append("declare const __vesmaHost: VesmaHost;")
    lines.append("")
    lines.append(
        "/** Bridge call → canonical JSON text parsed into a value (raw text on parse miss). */"
    )
    lines.append("function __call(verb: string, args: object): Promise<unknown> {")
    lines.append(
        "  return __vesmaHost.call(verb, args as Record<string, unknown>).then((text) => {"
    )
    lines.append("    try {")
    lines.append("      return JSON.parse(text) as unknown;")
    lines.append("    } catch {")
    lines.append("      return text;")
    lines.append("    }")
    lines.append("  });")
    lines.append("}")
    aggregate: list[str] = []
    for verb in ALL_STUB_VERBS:
        tool = by_name.get(verb)
        if tool is None:
            # A manifest verb vanished — the drift test catches this
            # against the pinned STUBS_TS; here we fail loud, never
            # silently generate a thinner API.
            raise ValueError(f"phase-1 verb absent from the manifest: {verb}")
        props, required, _drops = _schema_view(tool)
        is_mutation = verb in STUBBABLE_MUTATION_VERBS
        lines.append("")
        iface = _interface_name(verb)
        extra = [f"Bridge verb: {verb}"]
        if is_mutation:
            extra.append(
                "MUTATION surface (phase 2) — audited; sandbox-surface arg "
                "drops apply; see the vesma_code tool docs."
            )
        lines.append(_jsdoc(tool.description, extra=extra))
        lines.append(f"export interface {iface} {{")
        for pname, pschema in props.items():
            if not isinstance(pschema, dict):
                pschema = {}
            lines.append(f"  {_prop_doc(pname, pschema, required)}")
        if not props:
            lines.append("  readonly __empty: unique symbol;")
        lines.append("}")
        lines.append("")
        fn_doc_extra = [
            "Bridge verb: " + verb,
            "Returns the parsed JSON of the bridge response (raw text if not JSON).",
        ]
        if is_mutation:
            fn_doc_extra.append("MUTATION surface (phase 2) — audited; arg drops apply.")
        lines.append(_jsdoc(tool.description, extra=fn_doc_extra))
        lines.append(f"export function {verb}(args: {iface}): Promise<unknown> {{")
        lines.append(f'  return __call("{verb}", args);')
        lines.append("}")
        aggregate.append(f"  {_camel(verb)}: {verb},")
    lines.append("")
    lines.append(
        "/** The sandbox API surface (phase 1 reads + phase 2 mutations) — default export. */"
    )
    lines.append("const vesma = {")
    lines.extend(aggregate)
    lines.append("} as const;")
    lines.append("")
    lines.append("export default vesma;")
    lines.append("")
    return "\n".join(lines)


def generate_api_reference(tools: Sequence[_StubTool]) -> str:
    """The docstring API reference (the model-facing signature digest).

    One line per verb: ``vesma.method(args) — description``. This rides
    the ``vesma_code`` tool description (the «package.json-like»
    reference of §4.1) — bounded, deterministic, no schemas.
    """
    by_name = {t.name: t for t in tools}
    lines = [
        "Sandbox API (phase 1 reads + phase 2 mutations; mutations are audited "
        "and arg-dropped per the sandbox contract), called via the default export 'vesma':",
    ]
    for verb in ALL_STUB_VERBS:
        tool = by_name.get(verb)
        if tool is None:
            raise ValueError(f"phase-1 verb absent from the manifest: {verb}")
        props, required, _drops = _schema_view(tool)
        params = ", ".join(
            f"{name}: {_short_type(pschema if isinstance(pschema, dict) else {})}"
            + ("" if name in required else "?")
            for name, pschema in props.items()
        )
        desc = " ".join(str(tool.description or "").split())
        if verb in STUBBABLE_MUTATION_VERBS:
            desc = "[MUTATION] " + desc
        if len(desc) > 140:
            desc = desc[:137] + "..."
        lines.append(f"vesma.{_camel(verb)}({{{params}}}) — {desc}")
    return "\n".join(lines)


def _short_type(schema: dict[str, Any]) -> str:
    """Compact type label for the docstring reference (no unions)."""
    if "enum" in schema:
        return "enum"
    stype = schema.get("type")
    if stype == "array":
        items = schema.get("items")
        inner = _short_type(items) if isinstance(items, dict) else "unknown"
        return f"{inner}[]"
    if stype in ("integer", "number"):
        return "number"
    if stype in ("string", "boolean"):
        return str(stype)
    return "unknown"


#: The committed stubs — the PINNED generation output (filled by the
#: re-pin step below at authoring time); the drift test compares the
#: live generation against this constant byte-for-byte. Edit ONLY via
#: a conscious re-pin (regenerate + replace + wave-report note).
_PINNED_STUBS_TS: Final[
    str
] = r"""// vesma CodeMode stubs — DETERMINISTIC codegen output, do not edit.
// verbs: 21 (phase 1 read: 14, phase 2 mutations: 7; spec 2026-12-01 §4.2)
// DX search/describe helpers: CUT (ratified cut order §5 item 1) —
// signatures live in this file and the tool docstring reference only.
// Security pins: delete class not generated; no node:* imports (zlib excluded);
// mutation surfaces: arg drops applied (vesma_workflow without force);
// every mutation verb carries a mini threat model (vesma.codemode).

/** The host bridge client injected by the runner prelude. */
export interface VesmaHost {
  call(verb: string, args: Record<string, unknown>): Promise<string>;
}

declare const __vesmaHost: VesmaHost;

/** Bridge call → canonical JSON text parsed into a value (raw text on parse miss). */
function __call(verb: string, args: object): Promise<unknown> {
  return __vesmaHost.call(verb, args as Record<string, unknown>).then((text) => {
    try {
      return JSON.parse(text) as unknown;
    } catch {
      return text;
    }
  });
}

/**
 * Add a new entry to long-term memory. Tags MUST include: project:<slug>, agent:<slug>, and vesma:<subtype>. Valid subtypes: session, bug-pattern, learning, decision, rule, open-question, checkpoint, legacy.
 * Bridge verb: vesma_add
 * MUTATION surface (phase 2) — audited; sandbox-surface arg drops apply; see the vesma_code tool docs.
 */

export interface VesmaAddArgs {
    /** Text content to remember */
  content: string;
    /** Short title (auto-generated if omitted) */
  title?: string;
    /** Tags. REQUIRED: project:<slug>, agent:<slug>, vesma:<subtype>. Optional: task:<slug> (at most one — task scope, ADR-0027), severity:, stack:, applyTo:, source: prefixes. */
  tags: ReadonlyArray<string>;
    /** Optional specialist attribution — the executor ROLE behind this write (e.g. 'tech-lead', 'senior-system-engineer'). BARE slug, 1-64 chars of [a-z0-9_-], normalized to lowercase; the server mints the specialist:<slug> tag itself. Pure attribution (ADR-0050 addendum): it never overrides or replaces the enforced agent:<slug> identity. */
  specialist?: string;
    memory_type?: "note" | "fact" | "snippet" | "bookmark" | "conversation";
    /** Context Filter profile (M10). Auto-selected if omitted. */
  filter_profile?: "log" | "terminal" | "code" | "docs" | "web" | "default";
}

/**
 * Add a new entry to long-term memory. Tags MUST include: project:<slug>, agent:<slug>, and vesma:<subtype>. Valid subtypes: session, bug-pattern, learning, decision, rule, open-question, checkpoint, legacy.
 * Bridge verb: vesma_add
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 * MUTATION surface (phase 2) — audited; arg drops apply.
 */

export function vesma_add(args: VesmaAddArgs): Promise<unknown> {
  return __call("vesma_add", args);
}

/**
 * Batch coverage check: per-path verdict indexed / stale / parse-error / unindexed / poisoned (coverage honesty — trust is NOT here; verify with vesma_get_code_snippet).
 * Bridge verb: vesma_check_graph_coverage
 */

export interface VesmaCheckGraphCoverageArgs {
    /** Registered project id or name. */
  project_id: string;
    /** Repo-relative paths to check. */
  paths: ReadonlyArray<string>;
    /** Caller agent id (PG7 attribution). */
  agent: string;
    /** Caller session id (optional). */
  session?: string;
}

/**
 * Batch coverage check: per-path verdict indexed / stale / parse-error / unindexed / poisoned (coverage honesty — trust is NOT here; verify with vesma_get_code_snippet).
 * Bridge verb: vesma_check_graph_coverage
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_check_graph_coverage(args: VesmaCheckGraphCoverageArgs): Promise<unknown> {
  return __call("vesma_check_graph_coverage", args);
}

/**
 * Compress large content (tool output, logs, JSON) with ZERO data loss. The original is cached in SQLite keyed by its hash; the compressed output embeds a marker so the LLM can call vesma_retrieve to fetch the full original back. 70-90% token reduction. Inspired by headroom's CCR (Apache 2.0).
 * Bridge verb: vesma_compress
 * MUTATION surface (phase 2) — audited; sandbox-surface arg drops apply; see the vesma_code tool docs.
 */

export interface VesmaCompressArgs {
    /** Content to compress (>=500 chars to cache) */
  text: string;
    /** Filter profile (auto-detected if omitted) */
  profile?: "log" | "terminal" | "code" | "docs" | "web" | "default";
    /** Project slug to scope the cache entry (optional) */
  project?: string;
    /** A2 issuer ledger: your agent slug — recorded as the cache entry issuer so strict marker validation can later prove the marker was minted in your context (optional) */
  agent?: string;
    /** A2 issuer ledger: your session id — recorded with the agent slug as the issuer pair (optional) */
  session?: string;
}

/**
 * Compress large content (tool output, logs, JSON) with ZERO data loss. The original is cached in SQLite keyed by its hash; the compressed output embeds a marker so the LLM can call vesma_retrieve to fetch the full original back. 70-90% token reduction. Inspired by headroom's CCR (Apache 2.0).
 * Bridge verb: vesma_compress
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 * MUTATION surface (phase 2) — audited; arg drops apply.
 */

export function vesma_compress(args: VesmaCompressArgs): Promise<unknown> {
  return __call("vesma_compress", args);
}

/**
 * Run or refresh the context filter on an existing memory. Useful when auto_filter was off, or to re-filter with a different profile. Issuance-gated: only published/processed memories are filterable into context, and the returned clean_content is secret-scanned.
 * Bridge verb: vesma_filter
 * MUTATION surface (phase 2) — audited; sandbox-surface arg drops apply; see the vesma_code tool docs.
 */

export interface VesmaFilterArgs {
    /** ID of the memory to filter */
  memory_id: string;
    /** Context Filter profile (auto-selected if omitted) */
  profile?: "log" | "terminal" | "code" | "docs" | "web" | "default";
    /** Token budget for truncation (optional) */
  budget?: number;
    /** Caller project slug — the memory must belong to it (mismatch fails closed). Omit for operator semantics. */
  project?: string;
}

/**
 * Run or refresh the context filter on an existing memory. Useful when auto_filter was off, or to re-filter with a different profile. Issuance-gated: only published/processed memories are filterable into context, and the returned clean_content is secret-scanned.
 * Bridge verb: vesma_filter
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 * MUTATION surface (phase 2) — audited; arg drops apply.
 */

export function vesma_filter(args: VesmaFilterArgs): Promise<unknown> {
  return __call("vesma_filter", args);
}

/**
 * Read a line range FROM DISK for an indexed file (PG4): mtime+size+sha256 verified against the indexed record — a divergence yields a staleness marker, never content; the range is secret-scanned at issuance and ANY hit refuses fail-closed. Poisoned files (hit the secrets detector at index time) are refused permanently — only vesma_delete_graph_project clears them. No snippet cache. Token contract applies (whole-line drops).
 * Bridge verb: vesma_get_code_snippet
 */

export interface VesmaGetCodeSnippetArgs {
    /** Registered project id or name. */
  project_id: string;
    /** Repo-relative file path. */
  path: string;
    /** First line (1-based). */
  start_line: number;
    /** Last line inclusive. */
  end_line: number;
    /** Caller agent id (PG7 attribution). */
  agent: string;
    /** Caller session id (optional). */
  session?: string;
    /** Output budget (128-1M). */
  max_output_tokens?: number;
}

/**
 * Read a line range FROM DISK for an indexed file (PG4): mtime+size+sha256 verified against the indexed record — a divergence yields a staleness marker, never content; the range is secret-scanned at issuance and ANY hit refuses fail-closed. Poisoned files (hit the secrets detector at index time) are refused permanently — only vesma_delete_graph_project clears them. No snippet cache. Token contract applies (whole-line drops).
 * Bridge verb: vesma_get_code_snippet
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_get_code_snippet(args: VesmaGetCodeSnippetArgs): Promise<unknown> {
  return __call("vesma_get_code_snippet", args);
}

/**
 * Symbol outline of one indexed file (kinds, names, qnames, line ranges; signatures included — shapes, never bodies, PG1). Path is repo-relative and must stay inside the registered root (PG2). Parse failures ride along as an honesty marker. Token contract applies.
 * Bridge verb: vesma_get_file_outline
 */

export interface VesmaGetFileOutlineArgs {
    /** Registered project id or name. */
  project_id: string;
    /** Repo-relative file path. */
  path: string;
    /** Caller agent id (PG7 attribution). */
  agent: string;
    /** Caller session id (optional). */
  session?: string;
    /** Page cursor. */
  cursor?: number;
    /** Output budget (128-1M). */
  max_output_tokens?: number;
}

/**
 * Symbol outline of one indexed file (kinds, names, qnames, line ranges; signatures included — shapes, never bodies, PG1). Path is repo-relative and must stay inside the registered root (PG2). Parse failures ride along as an honesty marker. Token contract applies.
 * Bridge verb: vesma_get_file_outline
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_get_file_outline(args: VesmaGetFileOutlineArgs): Promise<unknown> {
  return __call("vesma_get_file_outline", args);
}

/**
 * The project-graph contract card for agents: node/edge kinds, token contract, index and trace limits, schema version; an optional project adds its volumes.
 * Bridge verb: vesma_get_graph_schema
 */

export interface VesmaGetGraphSchemaArgs {
    /** Registered project id or name (optional). */
  project_id?: string;
    /** Caller agent id (PG7 attribution). */
  agent: string;
    /** Caller session id (optional). */
  session?: string;
}

/**
 * The project-graph contract card for agents: node/edge kinds, token contract, index and trace limits, schema version; an optional project adds its volumes.
 * Bridge verb: vesma_get_graph_schema
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_get_graph_schema(args: VesmaGetGraphSchemaArgs): Promise<unknown> {
  return __call("vesma_get_graph_schema", args);
}

/**
 * Registered projects joined with their index status (volumes, poisoned count, last_indexed_at); registered-but-never-indexed stays visible.
 * Bridge verb: vesma_list_graph_projects
 */

export interface VesmaListGraphProjectsArgs {
    /** Caller agent id (PG7 attribution). */
  agent: string;
    /** Caller session id (optional). */
  session?: string;
}

/**
 * Registered projects joined with their index status (volumes, poisoned count, last_indexed_at); registered-but-never-indexed stays visible.
 * Bridge verb: vesma_list_graph_projects
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_list_graph_projects(args: VesmaListGraphProjectsArgs): Promise<unknown> {
  return __call("vesma_list_graph_projects", args);
}

/**
 * List the most recent memory entries.
 * Bridge verb: vesma_list_recent
 */

export interface VesmaListRecentArgs {
    limit?: number;
    /** Filter by tags (optional) */
  tags?: ReadonlyArray<string>;
    /** Filter by project */
  project?: string;
    /** ADR-0027 Phase 2 (epic #308): optional task scope — the BARE slug ([a-z0-9_-]{1,64}, no 'task:' prefix). Byte-identical to appending task:<slug> to tags (the F1 arm-C surface); composes with tags= by intersection. */
  task?: string;
}

/**
 * List the most recent memory entries.
 * Bridge verb: vesma_list_recent
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_list_recent(args: VesmaListRecentArgs): Promise<unknown> {
  return __call("vesma_list_recent", args);
}

/**
 * List all tags in the memory with their counts.
 * Bridge verb: vesma_list_tags
 */

export interface VesmaListTagsArgs {
  readonly __empty: unique symbol;
}

/**
 * List all tags in the memory with their counts.
 * Bridge verb: vesma_list_tags
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_list_tags(args: VesmaListTagsArgs): Promise<unknown> {
  return __call("vesma_list_tags", args);
}

/**
 * Project-graph status for one registered project: node/edge/file volumes, freshness (fresh %, last_indexed_at), parse failures ('clean ≠ proof' — they stay visible) and the poisoned-file count (PG3); a poisoned set made entirely of test-fixture paths carries a `hints` line pointing at code_graph.secret_allowlist. Read-only, audited.
 * Bridge verb: vesma_project_graph_status
 */

export interface VesmaProjectGraphStatusArgs {
    /** Registered project id or name. */
  project_id: string;
    /** Caller agent id (PG7 attribution). */
  agent: string;
    /** Caller session id (optional). */
  session?: string;
}

/**
 * Project-graph status for one registered project: node/edge/file volumes, freshness (fresh %, last_indexed_at), parse failures ('clean ≠ proof' — they stay visible) and the poisoned-file count (PG3); a poisoned set made entirely of test-fixture paths carries a `hints` line pointing at code_graph.secret_allowlist. Read-only, audited.
 * Bridge verb: vesma_project_graph_status
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_project_graph_status(args: VesmaProjectGraphStatusArgs): Promise<unknown> {
  return __call("vesma_project_graph_status", args);
}

/**
 * Recall the latest session context for a project from long-term memory. Use at the START of every session, after context compression, or whenever you notice gaps in project state. Returns the most recent checkpoint with goals, progress, and decisions.
 * Bridge verb: vesma_recall_context
 */

export interface VesmaRecallContextArgs {
    /** Project name (auto-detected from cwd if omitted) */
  project?: string;
    /** Optional caller agent slug (ADR-0035): feeds the native awareness heartbeat identity so recall calls participate in the peer-activity picture. Has NO effect on which checkpoints return. Same shape as the agent:<slug> tag contract: 1-64 chars [a-z0-9_-]. */
  agent?: string;
    /** Optional: specific aspect to focus on */
  query?: string;
    /** ADR-0027 Phase 2 (epic #308): optional task scope — the BARE slug ([a-z0-9_-]{1,64}, no 'task:' prefix). Byte-identical to the checkpoint tag filter plus task:<slug> (the F1 arm-C surface): returns only checkpoints saved under that task. */
  task?: string;
}

/**
 * Recall the latest session context for a project from long-term memory. Use at the START of every session, after context compression, or whenever you notice gaps in project state. Returns the most recent checkpoint with goals, progress, and decisions.
 * Bridge verb: vesma_recall_context
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_recall_context(args: VesmaRecallContextArgs): Promise<unknown> {
  return __call("vesma_recall_context", args);
}

/**
 * Retrieve the original uncompressed content for a CCR marker hash. If query is omitted: returns the full original. If query is provided: returns FTS5-ranked snippets from within the cached original. Use the hash from a [compressed: <hash> | ...] marker. Issued content is scanned for secrets: matched spans are redacted (<REDACTED:<pattern>>) in the response, which reports the count via 'redactions' (0 when clean); the stored original is preserved unchanged. A2 strict marker validation: pass validate_marker=true with original_chars (N from the marker) and your agent/session to require existence + integrity + issuer-provenance checks before any content is issued (fail-closed refusal otherwise).
 * Bridge verb: vesma_retrieve
 */

export interface VesmaRetrieveArgs {
    /** SHA-256 hash from a CCR marker */
  hash: string;
    /** Optional search query for snippet retrieval */
  query?: string;
    /** Number of snippets when query is provided */
  snippet_count?: number;
    /** Optional project slug: scope the lookup to this project's entries — a hash cached under another project is reported as not found */
  project?: string;
    /** A2 strict mode: validate the marker (existence + original_chars integrity + issuer provenance) before issuing. Defaults to the ccr.validate_markers config knob. */
  validate_marker?: boolean;
    /** N from the [compressed: <hash> | N→M chars] marker — enables the integrity check */
  original_chars?: number;
    /** Your agent slug — the trusted issuer context for the provenance check */
  agent?: string;
    /** Your session id — paired with agent as the trusted issuer context */
  session?: string;
}

/**
 * Retrieve the original uncompressed content for a CCR marker hash. If query is omitted: returns the full original. If query is provided: returns FTS5-ranked snippets from within the cached original. Use the hash from a [compressed: <hash> | ...] marker. Issued content is scanned for secrets: matched spans are redacted (<REDACTED:<pattern>>) in the response, which reports the count via 'redactions' (0 when clean); the stored original is preserved unchanged. A2 strict marker validation: pass validate_marker=true with original_chars (N from the marker) and your agent/session to require existence + integrity + issuer-provenance checks before any content is issued (fail-closed refusal otherwise).
 * Bridge verb: vesma_retrieve
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_retrieve(args: VesmaRetrieveArgs): Promise<unknown> {
  return __call("vesma_retrieve", args);
}

/**
 * Save current session context/checkpoint to long-term memory. Use PROACTIVELY to preserve: current goals, completed tasks, decisions made, active file paths, architecture notes. Call after completing significant work steps or before switching major tasks. Optional `agent`/`session` params are the validated identity channel: `agent` defaults to 'user'; presenting a `session` binds it to that agent server-side (first writer wins, later mismatches are rejected).
 * Bridge verb: vesma_save_context
 * MUTATION surface (phase 2) — audited; sandbox-surface arg drops apply; see the vesma_code tool docs.
 */

export interface VesmaSaveContextArgs {
    /** Project name (auto-detected from cwd if omitted) */
  project?: string;
    /** Current session goals */
  goals?: string;
    /** What has been completed */
  completed?: string;
    /** What is in progress */
  in_progress?: string;
    /** Key technical decisions and rationale */
  decisions?: string;
    /** Other critical context (file paths, architecture, gotchas) */
  context?: string;
    /** Agent identity for this checkpoint — the validated identity channel (defaults to 'user'). Must match the server-side session→agent binding when a session id is supplied. */
  agent?: string;
    /** Optional session id binding this checkpoint to a conversation. First presentation records the session→agent binding server-side; later calls with the same session but a different agent are rejected. */
  session?: string;
    /** ADR-0027 Phase 2 (epic #308): optional task scope — the BARE slug ([a-z0-9_-]{1,64}, no 'task:' prefix). Mints the task:<slug> tag on this checkpoint at the save boundary (one mint point, at most one task per record); recall it with task= on vesma_recall_context / vesma_search / vesma_list_recent. */
  task?: string;
    /** Optional specialist attribution — the executor ROLE (e.g. 'tech-lead'). BARE slug, 1-64 chars of [a-z0-9_-], lowercased; the save boundary mints the specialist:<slug> tag. Pure attribution (ADR-0050 addendum): never overrides the enforced agent:<slug> identity. */
  specialist?: string;
    /** Primary language of the checkpoint body (vesma-canon envelope). Omitted → the server config default; no language guessing is performed. */
  language?: "ru" | "en";
}

/**
 * Save current session context/checkpoint to long-term memory. Use PROACTIVELY to preserve: current goals, completed tasks, decisions made, active file paths, architecture notes. Call after completing significant work steps or before switching major tasks. Optional `agent`/`session` params are the validated identity channel: `agent` defaults to 'user'; presenting a `session` binds it to that agent server-side (first writer wins, later mismatches are rejected).
 * Bridge verb: vesma_save_context
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 * MUTATION surface (phase 2) — audited; arg drops apply.
 */

export function vesma_save_context(args: VesmaSaveContextArgs): Promise<unknown> {
  return __call("vesma_save_context", args);
}

/**
 * Search long-term memory using semantic + full-text hybrid search (RRF). Only searches 'published' knowledge units by default. Add status filter to query raw/processing/processed entries.
 * Bridge verb: vesma_search
 */

export interface VesmaSearchArgs {
    /** Natural language search query */
  query: string;
    /** Filter by tags (optional) */
  tags?: ReadonlyArray<string>;
    /** Restrict search to a project (optional) */
  project?: string;
    /** Optional caller agent slug (ADR-0035): feeds the native awareness heartbeat identity so search calls participate in the peer-activity picture. Has NO effect on which rows match. Same shape as the agent:<slug> tag contract: 1-64 chars [a-z0-9_-]. */
  agent?: string;
    /** ADR-0027 Phase 2 (epic #308): optional task scope — the BARE slug ([a-z0-9_-]{1,64}, no 'task:' prefix). Byte-identical to tags=['task:<slug>'] (the F1 arm-C surface): narrows results to entries of that task; composes with tags= by intersection (both must hold). */
  task?: string;
    /** Maximum results (default: 10) */
  limit?: number;
    /** When true, includes raw/processing entries in results (default: false — only published/processed). */
  include_raw?: boolean;
    /** ADR-0019: only entries whose served projection is the refined one (pipeline_state='refined'); legacy/NULL pipeline_state rows never match. */
  refined_only?: boolean;
    /** Filter by memory status (optional). Overrides include_raw. */
  status?: "raw" | "processing" | "processed" | "published" | "archived";
}

/**
 * Search long-term memory using semantic + full-text hybrid search (RRF). Only searches 'published' knowledge units by default. Add status filter to query raw/processing/processed entries.
 * Bridge verb: vesma_search
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_search(args: VesmaSearchArgs): Promise<unknown> {
  return __call("vesma_search", args);
}

/**
 * Search the project graph by name / qualified name / path (substring; exact hits outrank prefix, prefix outranks substring). Hybrid (W-H): when the symbol graph has ZERO hits, a bounded read-only literal scan of the registered root answers with match_kind:'literal' rows (path/line/snippet, secrets-redacted) and a fallback_used:true marker (absent on symbol hits; disable via code_graph.literal_fallback). Flag-gated walk section (ADR-0038, code_graph.search_walk, default off): when enabled, a separate walk: {origins, nodes, edges, truncated, epoch, walk_cursor/has_more} section answers the hits' neighbourhood (in+out, depth ≤ 2, PG1 rows, never mixed into results; its own walk_cursor page). Token contract: max_output_tokens 128-1M (default 3200), whole-row drops, strictly advancing cursor, has_more (results cursor + the walk section's own walk_cursor); signatures are opt-in via include_signature. Read-only, audited per agent.
 * Bridge verb: vesma_search_graph
 */

export interface VesmaSearchGraphArgs {
    /** Registered project id or name. */
  project_id: string;
    /** Name/qname/path substring. */
  query: string;
    /** Caller agent id (PG7 attribution). */
  agent: string;
    /** Caller session id (optional). */
  session?: string;
    /** Filter by node kind (optional). */
  kind?: "Project" | "File" | "Module" | "Class" | "Function" | "Method" | "Type" | "Command" | "Route";
    /** Max ranked rows per page. */
  limit?: number;
    /** Page cursor from the previous call. */
  cursor?: number;
    /** Walk-section page cursor from the previous call. */
  walk_cursor?: number;
    /** Output budget (128-1M); 4 UTF-8 bytes per token ceiling. */
  max_output_tokens?: number;
    /** Opt-in detail flag: include signatures. */
  include_signature?: boolean;
}

/**
 * Search the project graph by name / qualified name / path (substring; exact hits outrank prefix, prefix outranks substring). Hybrid (W-H): when the symbol graph has ZERO hits, a bounded read-only literal scan of the registered root answers with match_kind:'literal' rows (path/line/snippet, secrets-redacted) and a fallback_used:true marker (absent on symbol hits; disable via code_graph.literal_fallback). Flag-gated walk section (ADR-0038, code_graph.search_walk, default off): when enabled, a separate walk: {origins, nodes, edges, truncated, epoch, walk_cursor/has_more} section answers the hits' neighbourhood (in+out, depth ≤ 2, PG1 rows, never mixed into results; its own walk_cursor page). Token contract: max_output_tokens 128-1M (default 3200), whole-row drops, strictly advancing cursor, has_more (results cursor + the walk section's own walk_cursor); signatures are opt-in via include_signature. Read-only, audited per agent.
 * Bridge verb: vesma_search_graph
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_search_graph(args: VesmaSearchGraphArgs): Promise<unknown> {
  return __call("vesma_search_graph", args);
}

/**
 * Get Vesma health statistics and memory counts.
 * Bridge verb: vesma_stats
 */

export interface VesmaStatsArgs {
  readonly __empty: unique symbol;
}

/**
 * Get Vesma health statistics and memory counts.
 * Bridge verb: vesma_stats
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_stats(args: VesmaStatsArgs): Promise<unknown> {
  return __call("vesma_stats", args);
}

/**
 * Bulk tag operations across memories: rename a prefix, remove tags, or add tags. Action-based dispatch — the grouped pilot tool (vesma #97). action='rename' is the same as vesma_tags_rename; 'remove' drops exact (or, with wildcard=true, prefix-matched) tags; 'add' appends tags to memories matching a project/agent filter.
 * Bridge verb: vesma_tags
 * MUTATION surface (phase 2) — audited; sandbox-surface arg drops apply; see the vesma_code tool docs.
 */

export interface VesmaTagsArgs {
    /** rename: from_prefix->to_prefix (use from_prefix/to_prefix). remove: drop tags matching the tags list (exact match by default). add: append tags to memories matching the project/agent filter. */
  action: "rename" | "remove" | "add";
    /** Source prefix for rename (e.g. 'gcw:') */
  from_prefix?: string;
    /** Target prefix for rename (e.g. 'vesma:') */
  to_prefix?: string;
    /** Tags to remove or add (exact match). Required for action='remove' and 'add'. */
  tags?: ReadonlyArray<string>;
    /** Optional whitelist filter (rename only) */
  subtypes?: ReadonlyArray<string>;
    /** Prefix match (remove) vs exact. rename is prefix-based by design. */
  wildcard?: boolean;
    /** Preview without writing (default true) */
  dry_run?: boolean;
    /** Scope to a project slug (optional) */
  project?: string;
    /** Scope to an agent slug (optional) */
  agent?: string;
    /** rename: rename invalid subtypes to <to_prefix>legacy instead of skipping them */
  invalid_subtypes_to_legacy?: boolean;
}

/**
 * Bulk tag operations across memories: rename a prefix, remove tags, or add tags. Action-based dispatch — the grouped pilot tool (vesma #97). action='rename' is the same as vesma_tags_rename; 'remove' drops exact (or, with wildcard=true, prefix-matched) tags; 'add' appends tags to memories matching a project/agent filter.
 * Bridge verb: vesma_tags
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 * MUTATION surface (phase 2) — audited; arg drops apply.
 */

export function vesma_tags(args: VesmaTagsArgs): Promise<unknown> {
  return __call("vesma_tags", args);
}

/**
 * BFS over project_edges from one symbol. Resolution: an exact qname traces directly; a bare tail (e.g. 'update_fields') that resolves UNIQUELY also traces; an AMBIGUOUS tail returns a ranked candidate list (candidates:true, candidate_list with qname/kind/path/lines, max 10) plus a hint to re-run with the qualified name — a helpful payload, not an error; a missing symbol is a clear not-found. Depth ≤ 2, per-node fanout cap, total-work cap (the ADR-0030 walk discipline). Token contract applies.
 * Bridge verb: vesma_trace_path
 */

export interface VesmaTracePathArgs {
    /** Registered project id or name. */
  project_id: string;
    /** Symbol qualified name (exact or unique tail). */
  qname: string;
    /** Caller agent id (PG7 attribution). */
  agent: string;
    /** Caller session id (optional). */
  session?: string;
    /** BFS depth, 1-2. */
  depth?: number;
    /** Output budget (128-1M). */
  max_output_tokens?: number;
}

/**
 * BFS over project_edges from one symbol. Resolution: an exact qname traces directly; a bare tail (e.g. 'update_fields') that resolves UNIQUELY also traces; an AMBIGUOUS tail returns a ranked candidate list (candidates:true, candidate_list with qname/kind/path/lines, max 10) plus a hint to re-run with the qualified name — a helpful payload, not an error; a missing symbol is a clear not-found. Depth ≤ 2, per-node fanout cap, total-work cap (the ADR-0030 walk discipline). Token contract applies.
 * Bridge verb: vesma_trace_path
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 */

export function vesma_trace_path(args: VesmaTracePathArgs): Promise<unknown> {
  return __call("vesma_trace_path", args);
}

/**
 * Phase C usage-loop closure (ADR-0026 §C) — call ONCE per model turn, AFTER your model answered, to report how a previous vesma_assemble_context injection was used. THE CALLER IS THE HARNESS: the assembled window went into a model call, and this report records what came of it — the server never self-reports usage. Inputs: metrics_id = the id from the assemble result's 'usage_report' key (the assemble call being reported); block_ids_touched = the opaque block ordinals '"<metrics_id>:<i>"' exactly as they appeared in that assemble result's blocks — empty list is LEGITIMATE (the call used nothing); tokens_out = output token count of the model turn (optional); wrong_tool_flag = true when the call should not have gone to this tool at all (optional, default false). Every report is validated hostile-input style server-side and refused loudly on any non-conforming shape (unknown metrics_id included).
 * Bridge verb: vesma_usage_report
 * MUTATION surface (phase 2) — audited; sandbox-surface arg drops apply; see the vesma_code tool docs.
 */

export interface VesmaUsageReportArgs {
    /** Id of the assemble call being reported — the 'usage_report' key of that call's vesma_assemble_context result. */
  metrics_id: number;
    /** Opaque injected-block ordinals '"<metrics_id>:<i>"' the model actually used, from the assemble result's blocks. An EMPTY list is a legitimate report (touched nothing). */
  block_ids_touched: ReadonlyArray<string>;
    /** Optional output token count of the model turn built on the injected window. */
  tokens_out?: number;
    /** True when the call should not have gone to this tool at all. */
  wrong_tool_flag?: boolean;
}

/**
 * Phase C usage-loop closure (ADR-0026 §C) — call ONCE per model turn, AFTER your model answered, to report how a previous vesma_assemble_context injection was used. THE CALLER IS THE HARNESS: the assembled window went into a model call, and this report records what came of it — the server never self-reports usage. Inputs: metrics_id = the id from the assemble result's 'usage_report' key (the assemble call being reported); block_ids_touched = the opaque block ordinals '"<metrics_id>:<i>"' exactly as they appeared in that assemble result's blocks — empty list is LEGITIMATE (the call used nothing); tokens_out = output token count of the model turn (optional); wrong_tool_flag = true when the call should not have gone to this tool at all (optional, default false). Every report is validated hostile-input style server-side and refused loudly on any non-conforming shape (unknown metrics_id included).
 * Bridge verb: vesma_usage_report
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 * MUTATION surface (phase 2) — audited; arg drops apply.
 */

export function vesma_usage_report(args: VesmaUsageReportArgs): Promise<unknown> {
  return __call("vesma_usage_report", args);
}

/**
 * Workflow lifecycle management for a memory (vesma #96). Separates mutable workflow state (open/in-progress/blocked/resolved/done/withdrawn) from append-only tag classification. Action-based dispatch — same pattern as vesma_tags. 'set' transitions the status through a server-enforced state machine (blocked->done is forbidden; terminal states are final), acquires/releases a lock, and records every transition in an audit log. 'get' returns the current status + lock owner. 'history' returns the audit trail. Guardrails: stale-lock auto-release (>24h), idempotent transitions (no-op on same status), force-unlock (requires reason), per-memory rate limit.
 * Bridge verb: vesma_workflow
 * MUTATION surface (phase 2) — audited; sandbox-surface arg drops apply; see the vesma_code tool docs.
 */

export interface VesmaWorkflowArgs {
    /** set: transition status (requires memory_id, to, actor). get: return current status + lock. history: return the audit trail. */
  action: "set" | "get" | "history";
    /** Target memory id. */
  memory_id: string;
    /** Target status (action='set' only). blocked->done is forbidden — a blocked memory must resolve first. */
  to?: "open" | "in-progress" | "blocked" | "resolved" | "done" | "withdrawn";
    /** Free-form actor id (Phase 1 weak identity — NO authn/authz). Required for action='set'. */
  actor?: string;
    /** Human-readable reason. Required when force=true. */
  reason?: string;
    /** Max history rows (action='history' only). */
  limit?: number;
}

/**
 * Workflow lifecycle management for a memory (vesma #96). Separates mutable workflow state (open/in-progress/blocked/resolved/done/withdrawn) from append-only tag classification. Action-based dispatch — same pattern as vesma_tags. 'set' transitions the status through a server-enforced state machine (blocked->done is forbidden; terminal states are final), acquires/releases a lock, and records every transition in an audit log. 'get' returns the current status + lock owner. 'history' returns the audit trail. Guardrails: stale-lock auto-release (>24h), idempotent transitions (no-op on same status), force-unlock (requires reason), per-memory rate limit.
 * Bridge verb: vesma_workflow
 * Returns the parsed JSON of the bridge response (raw text if not JSON).
 * MUTATION surface (phase 2) — audited; arg drops apply.
 */

export function vesma_workflow(args: VesmaWorkflowArgs): Promise<unknown> {
  return __call("vesma_workflow", args);
}

/** The sandbox API surface (phase 1 reads + phase 2 mutations) — default export. */
const vesma = {
  add: vesma_add,
  checkGraphCoverage: vesma_check_graph_coverage,
  compress: vesma_compress,
  filter: vesma_filter,
  getCodeSnippet: vesma_get_code_snippet,
  getFileOutline: vesma_get_file_outline,
  getGraphSchema: vesma_get_graph_schema,
  listGraphProjects: vesma_list_graph_projects,
  listRecent: vesma_list_recent,
  listTags: vesma_list_tags,
  projectGraphStatus: vesma_project_graph_status,
  recallContext: vesma_recall_context,
  retrieve: vesma_retrieve,
  saveContext: vesma_save_context,
  search: vesma_search,
  searchGraph: vesma_search_graph,
  stats: vesma_stats,
  tags: vesma_tags,
  tracePath: vesma_trace_path,
  usageReport: vesma_usage_report,
  workflow: vesma_workflow,
} as const;

export default vesma;
"""

#: The single read-only handle the rest of the code imports.
STUBS_TS: Final[str] = _PINNED_STUBS_TS


def stubs_version() -> str:
    """The stubs pin — sha256 of the committed text, first 16 hex.

    The hello handshake carries this; a bridge and a sandbox generated
    from different schema generations refuse to talk (§4.1).
    """
    return hashlib.sha256(STUBS_TS.encode("utf-8")).hexdigest()[:16]


#: The static runner prelude — the child side of the protocol. Owned
#: stdout: every byte this process writes to stdout is a frame; the
#: console is redirected to stderr BEFORE user code loads (§4.1).
RUNNER_TS: Final[str] = r"""// vesma CodeMode sandbox runner — static prelude (protocol owner).
// Console goes to stderr BEFORE user code loads: stdout carries frames only.
for (const m of ["log", "info", "debug"] as const) {
  (console as Record<string, (...a: unknown[]) => void>)[m] = (...a: unknown[]) =>
    console.error(...a);
}

const enc = new TextEncoder();
const dec = new TextDecoder();

function frameBytes(obj: unknown): Uint8Array {
  const payload = enc.encode(JSON.stringify(obj));
  const head = enc.encode(payload.length.toString(16).padStart(8, "0") + "\n");
  const out = new Uint8Array(head.length + payload.length);
  out.set(head, 0);
  out.set(payload, head.length);
  return out;
}

async function writeAll(buf: Uint8Array): Promise<void> {
  let off = 0;
  while (off < buf.length) {
    off += await Deno.stdout.write(buf.subarray(off));
  }
}

function sendFrame(obj: unknown): Promise<void> {
  return writeAll(frameBytes(obj));
}

const reader = Deno.stdin.readable.getReader();
let rbuf = new Uint8Array(0);
let eof = false;

async function pull(): Promise<void> {
  if (eof) return;
  const { done, value } = await reader.read();
  if (done) {
    eof = true;
    return;
  }
  if (value && value.length) {
    const merged = new Uint8Array(rbuf.length + value.length);
    merged.set(rbuf, 0);
    merged.set(value, rbuf.length);
    rbuf = merged;
  }
}

async function readExact(n: number): Promise<Uint8Array | null> {
  while (rbuf.length < n) {
    if (eof) return rbuf.length === 0 && n > 0 ? null : rbuf; // caller distinguishes
    await pull();
  }
  const out = rbuf.subarray(0, n);
  rbuf = rbuf.slice(n);
  return out;
}

// EOF at a frame boundary → null; truncated frame → throw (fail-closed).
async function readFrame(): Promise<unknown | null> {
  const head = await readExact(9);
  if (head === null) return null;
  if (head.length < 9 || head[8] !== 0x0a) throw new Error("protocol_prefix_malformed");
  const length = parseInt(dec.decode(head.subarray(0, 8)), 16);
  if (!Number.isFinite(length) || length < 0) throw new Error("protocol_prefix_nan");
  const payload = await readExact(length);
  if (payload === null || payload.length !== length) throw new Error("protocol_truncated");
  return JSON.parse(dec.decode(payload)) as unknown;
}

const pending = new Map<number, { resolve: (v: string) => void; reject: (e: Error) => void }>();
let nextId = 1;

function hostCall(verb: string, args: Record<string, unknown>): Promise<string> {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    pending.set(id, { resolve, reject });
    void sendFrame({ type: "call", id, verb, args });
  });
}

function failAll(err: Error): void {
  for (const p of pending.values()) p.reject(err);
  pending.clear();
}

const argv = Deno.args;
const stubsVersion = argv[0] ?? "";
if (!stubsVersion) {
  console.error("runner: stubs version argument required");
  Deno.exit(2);
}

async function pump(): Promise<void> {
  for (;;) {
    const frame = await readFrame();
    if (frame === null) {
      failAll(new Error("protocol_host_eof"));
      return;
    }
    const msg = frame as Record<string, unknown>;
    const t = msg["type"];
    if (t === "hello_ok") continue;
    if (t === "call_result") {
      const id = msg["id"] as number;
      const p = pending.get(id);
      if (!p) throw new Error("protocol_unmatched_id");
      pending.delete(id);
      if (msg["ok"] === true) {
        p.resolve(msg["value"] as string);
      } else {
        p.reject(new Error(String(msg["value"] ?? "bridge_error")));
      }
      continue;
    }
    if (t === "aborted") {
      failAll(new Error("run_aborted:" + String(msg["reason"] ?? "unknown")));
      return;
    }
    throw new Error("protocol_unknown_type");
  }
}

async function main(): Promise<void> {
  await sendFrame({ type: "hello", protocol: 1, stubs_version: stubsVersion });
  const hello = await readFrame();
  if (
    hello === null ||
    (hello as Record<string, unknown>)["type"] !== "hello_ok"
  ) {
    throw new Error("protocol_handshake_refused");
  }
  void pump();
  (globalThis as Record<string, unknown>)["__vesmaHost"] = { call: hostCall };
  const mod = (await import("./user_code.ts")) as {
    default?: () => Promise<unknown>;
  };
  if (typeof mod.default !== "function") {
    throw new Error("user_code_default_export_must_be_function");
  }
  const result = await mod.default();
  let text: string;
  if (typeof result === "string") {
    text = result;
  } else {
    const s = JSON.stringify(result);
    text = s === undefined ? String(result) : s;
  }
  await sendFrame({ type: "result", value: text });
  // the result IS the protocol's last word — exit immediately so the
  // host reaps a clean exit instead of a teardown kill (pump() never
  // returns by design; Deno.exit drops it)
  Deno.exit(0);
}

main().catch((err: unknown) => {
  // A user-code error is a NORMAL run outcome — reported as data
  // (ADR-0002), bounded, then a clean exit.
  const msg = err instanceof Error ? err.message : String(err);
  void sendFrame({
    type: "result",
    value: JSON.stringify({ error: msg.slice(0, 500) }),
  }).finally(() => {
    Deno.exit(0);
  });
});
"""


def regenerate_pinned_stubs(tools: Sequence[_StubTool]) -> str:
    """Regenerate the pinned text (used by tests and conscious re-pins)."""
    return generate_stubs(tools)


__all__ = [
    "ALL_STUB_VERBS",
    "PHASE1_VERBS",
    "PHASE2_VERBS",
    "RUNNER_TS",
    "STUBS_TS",
    "generate_api_reference",
    "generate_stubs",
    "regenerate_pinned_stubs",
    "stubs_version",
]
