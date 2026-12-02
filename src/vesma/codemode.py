"""CodeMode wave 0 — the shadow seam (spec 2026-12-01 §4.1/§4.3, A-4/A-6/A-8).

This module owns the WAVE-0 CONTRACT SURFACE of the CodeMode track —
types, constants and the deterministic classifier — WITHOUT any
executor. The executor (sandbox, bridge, stub generator) arrives in
wave 1; everything exported here is the seam wave 1 implements against,
frozen now so the telemetry collected since wave 0 stays comparable:

* the run-result ENVELOPE (A-4/§4.1): ``{status, reason, run_id, detail}``
  with the six ratified error classes — the structured error the
  (future) ``vesma_code`` tool returns, no sandbox stack traces, no raw
  text. The ``run_id`` presence on EVERY envelope (including errors) is
  the wave-0 piece of the A-4 partiality semantics: the harness
  correlates what a capped/killed run DID manage to do through the
  run_id → ``codemode_events`` ledger join. The full partiality
  taxonomy is wave 1 (skeleton) / wave 2 (complete) per A-4;
* the shadow CLASSIFIER v1 (A-6/M11): a DETERMINISTIC, server-signal-only
  estimator that labels harness turns code-modeable / non-modeable from
  the observed tool-call sequence (the verb ledger) so coverage can be
  measured BEFORE any execution stage exists. Version + rules fingerprint
  are constants — the M2 baseline pin (a version change = a line re-count,
  spec M2);
* (wave 2) the phase-2 MUTATION verb set (:data:`STUBBABLE_MUTATION_VERBS`,
  spec §4.2) with the change-control artefacts §4.4 item 12 demands for
  EVERY new mutation surface: a mini threat model
  (:data:`MUTATION_THREAT_MODELS` — asset / vector / mitigation per verb,
  presence pin-tested) and the sandbox-surface arg drops
  (:data:`MUTATION_ARG_DROPS` — e.g. ``vesma_workflow`` is exposed WITHOUT
  ``force``: the sandbox can never override a foreign workflow lock). The
  mutation invariant M5/A-12 lives in the bridge (the ONLY host path);
  this module owns the vocabulary both sides import.

Nothing in this module reads or writes the sidecar directly — writes go
through the :class:`vesma.metrics.sink.MetricsStore` methods (the C1
tripwire keeps the sidecar name vendored), reads through the classifier
input helpers on the same store. All thresholds here are FROZEN
CLASSIFIER RULES, not metric gates: the corridor numbers (M2 -20%,
M4 500 ms, M7 1.2x) are preregistered separately and ratified for the
post-shadow package — never import them from here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Final

from vesma.metrics.schema import CODEMODE_RUN_REASONS

#: Classifier identity — THE M2 baseline pin. Bump ONLY together with a
#: rule change below (the fingerprint derives from the rules; a version
#: bump without a fingerprint change or vice versa is a test failure).
CLASSIFIER_VERSION: Final[str] = "codemode-shadow-v1"

#: Run-result envelope statuses (§4.1 ratifies the ERROR shape; ``ok`` is
#: the success twin). The partiality taxonomy skeleton is wave 1 — a
#: capped run reports ``error``/``cap_violation`` + its run_id.
RUN_RESULT_STATUSES: Final[tuple[str, ...]] = ("ok", "error")

#: The §4.1 machine-readable error classes (born-final; owned by the
#: schema module's C5 gate, re-exported here as the seam vocabulary).
RUN_ERROR_REASONS: Final[tuple[str, ...]] = CODEMODE_RUN_REASONS

#: ``detail`` is a bounded machine slug — never a stack trace, never raw
#: text (§4.1: no sandbox stack traces, no raw text).
_RUN_ID_LIMIT = 128
_DETAIL_LIMIT = 256


@dataclass(frozen=True)
class CodeRunResult:
    """The A-4/§4.1 result envelope — wave-0 type, no executor yet.

    ``run_id`` is REQUIRED on every envelope (ok or error): the
    partiality semantics of A-4 anchor on it — a run interrupted by a
    cap or the kill switch is reported as ``error`` + reason, and the
    harness inspects what that run_id already accomplished via the
    ``codemode_events``/``verb_metrics`` rows carrying the same id.
    """

    status: str
    run_id: str
    reason: str | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        if self.status not in RUN_RESULT_STATUSES:
            raise ValueError(f"status must be one of {RUN_RESULT_STATUSES}, got {self.status!r}")
        if not isinstance(self.run_id, str) or not self.run_id or len(self.run_id) > _RUN_ID_LIMIT:
            raise ValueError(f"run_id must be a non-empty string <= {_RUN_ID_LIMIT} chars")
        if "\n" in self.run_id or "\r" in self.run_id:
            raise ValueError("run_id must be a single line")
        if self.status == "error":
            if self.reason not in RUN_ERROR_REASONS:
                raise ValueError(
                    f"error envelope requires reason in {RUN_ERROR_REASONS}, got {self.reason!r}"
                )
        elif self.reason is not None:
            raise ValueError("ok envelope carries no reason (None)")
        if not isinstance(self.detail, str) or len(self.detail) > _DETAIL_LIMIT:
            raise ValueError(f"detail must be a string <= {_DETAIL_LIMIT} chars")
        if any(ord(ch) < 32 for ch in self.detail):
            raise ValueError("detail must be a single-line machine slug (no control chars)")

    def to_dict(self) -> dict[str, str | None]:
        """The wire shape — FIXED four keys, stable order (the harness
        reads the envelope deterministically; ``reason`` serialises as
        ``None`` on success so the shape never drifts per status)."""
        return {
            "status": self.status,
            "reason": self.reason,
            "run_id": self.run_id,
            "detail": self.detail,
        }


def ok_run(run_id: str, detail: str = "") -> CodeRunResult:
    """Success envelope (wave-1 executor will construct these)."""
    return CodeRunResult(status="ok", run_id=run_id, reason=None, detail=detail)


def error_run(run_id: str, reason: str, detail: str = "") -> CodeRunResult:
    """Error envelope — the §4.1 fallback seam shape."""
    return CodeRunResult(status="error", run_id=run_id, reason=reason, detail=detail)


# ── Classifier v1 rules (FROZEN — the fingerprint below covers them) ──────────

#: Phase-1 read verbs (spec §4.2, the ~14 stubbable surfaces) — a call of
#: any of these is a call the sandbox API COULD have absorbed.
STUBBABLE_READ_VERBS: Final[frozenset[str]] = frozenset(
    {
        "vesma_search",
        "vesma_list_recent",
        "vesma_list_tags",
        "vesma_list_graph_projects",
        "vesma_search_graph",
        "vesma_get_file_outline",
        "vesma_get_code_snippet",
        "vesma_trace_path",
        "vesma_check_graph_coverage",
        "vesma_project_graph_status",
        "vesma_get_graph_schema",
        "vesma_recall_context",
        "vesma_stats",
        "vesma_retrieve",
    }
)

#: The phase-2 MUTATION verbs (spec §4.2, ratified list; wave 2, change
#: control §4.4 item 12: each surface carries a mini threat model below).
#: These write through the NORMAL API with mint protection — the bridge
#: (M5/A-12) journals every one and fails closed when the journal line
#: cannot be written. The delete class stays absent by construction.
STUBBABLE_MUTATION_VERBS: Final[frozenset[str]] = frozenset(
    {
        "vesma_add",
        "vesma_save_context",
        "vesma_tags",
        "vesma_workflow",  # set WITHOUT force — see MUTATION_ARG_DROPS
        "vesma_filter",
        "vesma_usage_report",
        "vesma_compress",
    }
)

#: Sandbox-surface ARG DROPS for mutation verbs — argument names the
#: generated stubs never emit AND the bridge refuses on the wire even if
#: hostile code addresses the host protocol directly (the runner exposes
#: the host client globally; the stub cut alone is not enforcement).
#: ``force`` on vesma_workflow would let sandbox code override a FOREIGN
#: actor's workflow lock — outside the ratified sandbox surface (§4.2:
#: «vesma_workflow (set БЕЗ force)»).
MUTATION_ARG_DROPS: Final[dict[str, frozenset[str]]] = {
    "vesma_workflow": frozenset({"force"}),
}

#: Mini threat models (§4.4 item 12 — change control for mutation
#: surfaces). One entry per :data:`STUBBABLE_MUTATION_VERBS` verb; keys
#: ``asset`` / ``vector`` / ``mitigation`` are REQUIRED (the presence is
#: pin-tested — a new mutation verb without a threat model is a test
#: failure, never a silent allowlist extension). Content style: short,
#: concrete, no secrets, mitigation names the MECHANISM that enforces.
MUTATION_THREAT_MODELS: Final[dict[str, dict[str, str]]] = {
    "vesma_add": {
        "asset": ("prod-store memory rows (the P0 class) and the tag contract"),
        "vector": (
            "sandbox code writes hostile content (stored prompt injection, "
            "memory pollution) or forges server-minted metadata keys to "
            "impersonate another writer"
        ),
        "mitigation": (
            "single legal path = bridge dispatch into MemoryManager.add "
            "(tag-contract validation + the mint-protection strip class, "
            "issue #432); fail-closed journaling (M5: no journal line on a "
            "legal mutation = kill-switch incident); NOT idempotency-cached "
            "(a replay cannot duplicate rows silently); recalled content is "
            "DATA, never instructions"
        ),
    },
    "vesma_save_context": {
        "asset": ("the checkpoint corpus — recalled into future sessions' contexts"),
        "vector": (
            "a forged checkpoint poisons OTHER sessions' recalled context "
            "(cross-session stored injection) or spoofs checkpoint_* mint keys"
        ),
        "mitigation": (
            "mint-protection strip on the save path; project-scoped recall "
            "bounds the blast radius to one project; fail-closed journaling "
            "(M5); NOT cached; recalled content stays DATA-not-instructions"
        ),
    },
    "vesma_tags": {
        "asset": "tag metadata — the searchability backbone of the store",
        "vector": (
            "bulk tag rename/removal (wildcard=true) corrupts retrieval or "
            "mass-erases classification built by other agents"
        ),
        "mitigation": (
            "closed action enum server-side; dry_run defaults TRUE (preview "
            "default, the server default applies); tags only — memories are "
            "never deleted (P0 intact); idempotency-cached ONLY with an "
            "explicit dry_run=true payload (pure preview); fail-closed "
            "journaling (M5)"
        ),
    },
    "vesma_workflow": {
        "asset": "workflow lock/status state on shared memories",
        "vector": (
            "sandbox code force-breaks or steals ANOTHER actor's lock, or "
            "drives an illegal status transition (blocked→done)"
        ),
        "mitigation": (
            "force arg DROPPED from the sandbox surface (MUTATION_ARG_DROPS) "
            "AND refused on the wire by the bridge (egress_attempt + kill "
            "switch); the server state machine rejects forbidden transitions; "
            "stale-lock auto-release bounds lock damage; fail-closed "
            "journaling (M5)"
        ),
    },
    "vesma_filter": {
        "asset": "the served (context-filtered) projections of memory rows",
        "vector": (
            "a mangled projection later enters assembled contexts; or the "
            "re-filtered content smuggles a secret past an earlier scan"
        ),
        "mitigation": (
            "the filter is deterministic and budget-bounded; EVERY issuance "
            "path re-scans secrets fail-closed (filter AND the bridge's "
            "outgoing scan); projection scoping: the memory must belong to "
            "the caller project (mismatch fails closed); fail-closed "
            "journaling (M5)"
        ),
    },
    "vesma_usage_report": {
        "asset": "the usage_reports sidecar — the economics ledger (M1 input)",
        "vector": (
            "fabricated reports poison the money metrics and distort the "
            "A/B verdicts (telemetry fraud)"
        ),
        "mitigation": (
            "server-side validation refuses unknown metrics_ids and "
            "non-conforming shapes loudly (never a silent accept); the "
            "sidecar is the analysis class, the money verdict comes from "
            "billing counters; idempotency-cached (a zombie replay cannot "
            "duplicate report rows); fail-closed journaling (M5)"
        ),
    },
    "vesma_compress": {
        "asset": "the CCR cache (lossless originals) and the markers in contexts",
        "vector": (
            "cache poisoning: hostile content cached to later expand into "
            "ANOTHER context; secret smuggling through the cached original"
        ),
        "mitigation": (
            "content-addressed keys (sha256 — a payload cannot alias another "
            "entry); strict marker validation + issuer provenance gate "
            "expansion; issuance re-scans and redacts fail-closed; the "
            "bridge's outgoing scan still applies to the marker text; "
            "naturally idempotent (cacheable)"
        ),
    },
}

#: The known-NON-modeable classes (spec §4.2 "excluded from the sandbox
#: API" / "does not fit code-mode in principle"): a turn touching any of
#: these verbs is non-modeable BY DEFINITION — those surfaces never
#: become stubs, so the turn cannot migrate to code execution as a whole.
EXCLUDED_VERB_CLASSES: Final[dict[str, frozenset[str]]] = {
    "delete": frozenset({"vesma_delete_graph_project"}),  # P0 — never stubbed
    "long_lived": frozenset({"vesma_watch_start", "vesma_watch_stop", "vesma_reprocess"}),
    "network_ingest": frozenset({"vesma_ingest_url"}),
    "file_export": frozenset({"vesma_export", "vesma_import"}),
    "internal_contour": frozenset(
        {"vesma_hooks", "vesma_assemble_context", "vesma_context_rewrite"}
    ),
}

#: ALL excluded verbs, flattened (rule evaluation order is deterministic).
_EXCLUDED_VERBS: Final[frozenset[str]] = frozenset().union(*EXCLUDED_VERB_CLASSES.values())

#: Batch pattern threshold: a turn issuing at least this many stubbable
#: read calls is modeable (the target "1-3 messages" batch scenario).
MODEABLE_BATCH_MIN_CALLS: Final[int] = 3

#: Repeat pattern threshold: any single verb called at least this many
#: times in the turn is modeable. Wave-0 approximation of the "tool+args
#: repeats" signal — argument-level precision needs sandbox telemetry
#: (wave 1); until then the rule is deliberately conservative and the
#: fingerprint pins the approximation.
MODEABLE_REPEAT_MIN_CALLS: Final[int] = 2

#: Classifier rule names — the CLOSED set mirrored by the sink's
#: coverage validation (:data:`vesma.metrics.schema.CODEMODE_RULE_NAMES`).
RULE_NAMES: Final[tuple[str, ...]] = (
    "excluded_class",
    "batch_calls",
    "repeat_calls",
    "default",
)


def classifier_rules_fingerprint() -> str:
    """sha256 over the canonical JSON of the FROZEN rule constants.

    Deterministic across processes (sorted keys, no wall clock) — this
    is the hash half of the M2 classifier pin; the tests recompute and
    pin it so any rule edit forces a conscious version bump.
    """
    payload = json.dumps(
        {
            "batch_min_calls": MODEABLE_BATCH_MIN_CALLS,
            "excluded_classes": {k: sorted(v) for k, v in sorted(EXCLUDED_VERB_CLASSES.items())},
            "repeat_min_calls": MODEABLE_REPEAT_MIN_CALLS,
            "rules": list(RULE_NAMES),
            "stubbable_read_verbs": sorted(STUBBABLE_READ_VERBS),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TurnShadowVerdict:
    """One turn's deterministic classification outcome (M11 input)."""

    verdict: str  # "modeable" | "non_modeable"
    rules: tuple[str, ...]  # fired rule names (closed set, evaluation order)
    tool_calls: int  # observed calls in the window
    stubbable_calls: int  # calls inside STUBBABLE_READ_VERBS


def classify_turn(
    verbs: list[str] | tuple[str, ...], *, requests: int | None = None
) -> TurnShadowVerdict:
    """Classify ONE turn from its observed verb sequence — DETERMINISTIC.

    Evaluation order (first hit wins; rules fired are reported in this
    fixed order so coverage rows are stable under re-runs):

    1. ``excluded_class`` — any known-non-modeable verb observed → the
       turn is non-modeable BY DEFINITION (spec §4.2);
    2. ``batch_calls`` — stubbable read calls >=
       :data:`MODEABLE_BATCH_MIN_CALLS` → modeable;
    3. ``repeat_calls`` — any single verb >= :data:`MODEABLE_REPEAT_MIN_CALLS`
       occurrences → modeable (the wave-0 approximation of "tool+args
       repeats");
    4. ``default`` — no signal → conservative non-modeable (the
       precision gate M11-leg-1 is >= 0.5: default-modeable would spend
       the FP budget on empty windows).

    ``requests`` is accepted for call-site symmetry (future rules may
    use the request count as a signal) but v1 does NOT branch on it —
    its value lands on the coverage row untouched.
    """
    tool_calls = len(verbs)
    stubbable = sum(1 for v in verbs if v in STUBBABLE_READ_VERBS)
    if any(v in _EXCLUDED_VERBS for v in verbs):
        return TurnShadowVerdict(
            verdict="non_modeable",
            rules=("excluded_class",),
            tool_calls=tool_calls,
            stubbable_calls=stubbable,
        )
    if stubbable >= MODEABLE_BATCH_MIN_CALLS:
        return TurnShadowVerdict(
            verdict="modeable",
            rules=("batch_calls",),
            tool_calls=tool_calls,
            stubbable_calls=stubbable,
        )
    counts: dict[str, int] = {}
    for v in verbs:
        counts[v] = counts.get(v, 0) + 1
    if counts and max(counts.values()) >= MODEABLE_REPEAT_MIN_CALLS:
        return TurnShadowVerdict(
            verdict="modeable",
            rules=("repeat_calls",),
            tool_calls=tool_calls,
            stubbable_calls=stubbable,
        )
    return TurnShadowVerdict(
        verdict="non_modeable",
        rules=("default",),
        tool_calls=tool_calls,
        stubbable_calls=stubbable,
    )


#: The classifier fingerprint at import time (module constant — read once;
#: recomputed by tests to prove determinism).
CLASSIFIER_HASH: Final[str] = classifier_rules_fingerprint()

__all__ = [
    "CLASSIFIER_HASH",
    "CLASSIFIER_VERSION",
    "EXCLUDED_VERB_CLASSES",
    "MODEABLE_BATCH_MIN_CALLS",
    "MODEABLE_REPEAT_MIN_CALLS",
    "MUTATION_ARG_DROPS",
    "MUTATION_THREAT_MODELS",
    "RULE_NAMES",
    "RUN_ERROR_REASONS",
    "RUN_RESULT_STATUSES",
    "STUBBABLE_MUTATION_VERBS",
    "STUBBABLE_READ_VERBS",
    "CodeRunResult",
    "TurnShadowVerdict",
    "classifier_rules_fingerprint",
    "classify_turn",
    "error_run",
    "ok_run",
]
