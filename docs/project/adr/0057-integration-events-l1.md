# ADR-0057: L1 Integration Events — the Harness-Neutral Memory Integration Contract

- **Status:** Accepted (with conditions) — 2026-12-15 (Architectural Committee ratification; chair = Tech Lead, Product Architect — recommend, Senior Security — conditional, conditions folded into §8 of the specification). Conditions: every NEW adapter, observer, or capability enters only through the §8 admission checklist, and the open points register of the specification (§11) stays open as tracked work.
- **Specification:** `docs/project/integration-events-l1.md` — the authoritative chapter text; this ADR records the decision and rationale, the specification carries the full contract.
- **Implementation:** first conforming-adapter evidence — the W6a zcode spike kit (References); conformance tooling lands with the W5 audit wave (open point 3).
- **Number:** `0057` reserved against `origin/main` `8e2b6fd` (max existing ADR-0055; no race, verified 2026-12-15)
- **Participants:** Tech Lead (chair), Product Architect, Senior Security Engineer.

## Context

The owner's directive sets the frame: "our solution must not depend on a specific agent or vendor; hooks are not a zcode monopoly; the memory server serves more than zcode or VS Code." Until now the automation layer grew against one harness; every new harness meant re-deriving the integration. On 2026-12-15 the Architectural Committee ratified the harness-neutral chapter ("Vendor-neutral memory integration specification", second convocation) — the Tech Lead in the chair, the Product Architect recommending, the Senior Security Engineer accepting conditionally with the conditions folded into the admission checklist (§8 of the specification).

The owner amended the draft the same day: **"degradation ≠ castration"** — full memory function on ANY harness, and where native hooks are missing, vesma implements the event itself. Every event therefore names THREE transports in preference order — native-hook adapter → vesma-observer → instructions-pull; the ladder changes the TRANSPORT of an event, never its function.

Two audit incidents form the evidence base and harden the conditions: the 2026-11-30 silent death of auto-collect (configuration present, function dead) made liveness probes mandatory — "the file is in place" is not evidence; the 2026-12-15 hook-config nesting incident (hook arrays silently ignored by the harness) made live end-to-end verification mandatory at admission.

## Decision

Seven nodes; the full contract text lives in the specification.

### 1. Three levels; enrichment is a flag, not a tier

**L0** — universal access (the MCP plane plus the token contour, ADR-0055/ADR-0052); **L1** — this chapter: the semantic integration contract for ALL harnesses; **L2** — thin declarative per-harness adapters carrying capability flags. Enrichment (extra hook events, env caps, output rewriting) is a property of an adapter and never gates conformance. The chapter lives in this repository (`docs/project/`), not in a mirror.

### 2. Six semantic events

Events describe the integration moment, never a vendor's hook type. **MUST:** `pre-model-assemble` (gate G0a; ≤300 ms interactive evidence base), `post-tool-capture` (secret scan fail-closed before any content is issued), `stop-checkpoint` (gate G3). **SHOULD:** `session-start` (G1), `pre-compaction-archive` (ADR-0018 line), `usage-report` (G0b; an empty report is a legitimate report). The instruction-driven baseline (G1–G4) passes on a harness with zero hooks: full function everywhere — automation is enrichment, never a dependency.

### 3. The transport ladder

Every event carries three transports in preference order: **T1** native-hook adapter (the harness fires the moment; a thin L2 adapter maps it to the L1 event), **T2** vesma-observer (a vesma sidecar tails the harness's own artifacts and/or writes into its natively auto-loaded memory files — the auto-load IS the delivery channel), **T3** instructions-pull (the floor: the model performs the event per the G1–G4 discipline). Transports degrade LOUDLY — client/server counter pairs make a growing gap a visible signal; security gates refuse fail-closed on every transport. Nothing is ever silently absent.

### 4. Declared capabilities — no runtime probing

A harness's integration is a declarative manifest in the `components.d` family (`vesma.component/v1`-style strict validation, drop-in directory): harness identity slug, the six events each with its transport and native source, enrichment capability flags, conformance-tier claim. Runtime probing of the harness is rejected. Every capability flag MUST have a kill-switch that works without reinstall; a flag without one is a conformance failure.

### 5. Identity rules

One agent slug per harness — a shared slug breaks session→agent binding, trails, alarms and attribution. Strict on write, lax on read: cross-harness reads are safe; cross-harness writes are refused. A session binds to exactly one agent slug (first writer wins).

### 6. The §8 admission checklist — the trusted-boundary gate

Any new adapter, observer, or capability enters only through the checklist (mini-threat-model + change-control; CodeMode precedent 2026-12-01). MUST invariants: token per call from a 0600 file (ADR-0052 contour); content-free logs; the server as the single enforcement point — the adapter is a dumb pipe; fail-open + loudly on the agent-turn path, fail-closed on security surfaces; liveness evidence — a fired event recorded end-to-end. Enrichment invariants: vesma's secret scan BEFORE any vendor-adjacent display window; vendor + capability + version logged on every enrichment path; the per-capability kill-switch. Observers additionally: read-only against the harness's artifacts (writes only to the vesma store and its declared auto-loaded memory files) and their own mini-threat-model. The zcode adapter (W6a line) passed this shape and is the reference conforming adapter.

### 7. Conformance — the W5 audit metric

Conformance is the harness×event matrix with present/liveness columns plus a per-harness tier: **full-hooks** (all six events at T1), **partial** (some events at T1/T2), **instructions-only** (all events at T3 — full function, zero automation). A liveness probe is mandatory for any "present" cell; adoption claims bind to tiers. The matrix runs inside `scripts/audit` once the W5 wave lands.

## Consequences

**Positive.** Plugging a new harness in becomes a declarative act, not a re-architecture; vendor neutrality is enforced by construction (the contract names moments, not vendors); degradation is visible by design (counter pairs, liveness probes) — the 2026-11-30 silent-death class is closed; the W5 audit line gains a first-class, toolable metric.

**Negative.** Every new adapter/observer/capability now pays the checklist toll (mini-threat-model + change-control) before merge; the T2 observer mechanics (tail formats, memory-file write-back rules) and its threat model are still open; per-event latency budgets beyond the pre-model ≤300 ms are unmeasured; conformance is manual until the W5 tooling lands.

**Design requirement (owner directive, 2026-12-15).** A future vesma OWN harness natively implements all six events — the observer surrogates become unnecessary by construction — and the §8 checklist doubles as its design requirements (token contour 0600 per call, content-free logs, fail-open + loud on the agent-turn path, fail-closed security gates, declared capabilities without probing).

## Alternatives considered

| Alternative | Why rejected |
|---|---|
| An "enrichment tier" above the conformance tiers | enrichment is a flag property, not a tier; tiers must never gate function |
| Hosting L1 in the vesma-specs mirror | mirrors drift (committee decision 2026-12-15); the chapter lives in this repo |
| Runtime probing of harness capabilities | fragile and invasive; declarations only |
| A shared agent slug across harnesses | breaks session→agent binding, trails, alarms, attribution |
| A second admission register beside the ADR-0034 line | §8 joins the ADR-0034 own-protocol verbs; one register per line |

## References

- Specification: `docs/project/integration-events-l1.md` — the full contract; §11 open points register; §12 rejected alternatives.
- ADR-0034 — the own-protocol line and the admission-register verbs §8 joins.
- ADR-0052 / ADR-0055 — the L0 access layer (token contour; the MCP plane as contract).
- ADR-0018 — the context-rewrite line behind `pre-compaction-archive`.
- W6a zcode spike kit (`handoff/vesma-w6a-hook-spike-kit-20261214.md`) — first conforming-adapter evidence; the 2026-12-15 nesting incident, stage-1 — team-local reference, not a repository path.
- Vendor follow-up (enrichment request): `handoff/vesma-vendor-followup-comment-body-20261215.md` — team-local reference.
- Architectural Committee 2026-12-15 records — memory cards `831ae602` (decision), `0c73fad0` (owner amendment), `e8be2542` (own-harness directive), `a94ba044` (superseded queue card) — team-local references, not repository paths.

---
Source: Architectural Committee verdict of 2026-12-15 ("Vendor-neutral memory integration specification", second convocation) + the owner's directives of 2026-12-15; authored by GCW Tech Writer from the ratified specification; the committee chair commits after review.
