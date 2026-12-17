# Memory Integration Contract — L1 Integration Events (Harness-Neutral)

**Status:** Ratified (Architectural Committee 2026-12-15; Product Architect — recommend, Senior Security — conditional; conditions folded into §8)
**Scope:** the harness↔vesma integration contract for ALL harnesses and agents — vendor-neutral by directive of the owner ("our solution must not depend on a specific agent or vendor; hooks are not a zcode monopoly; the memory server serves more than zcode or VS Code")
**Line:** a chapter of the own-protocol family established by [ADR-0034](adr/0034-memory-engine-switch-protocol.md); the admission register and its verbs (§8) are shared with that line
**Companions:** [ADR-0057](adr/0057-integration-events-l1.md) (decision record for this chapter), W6a zcode spike kit (`handoff/vesma-w6a-hook-spike-kit-20261214.md`, first conforming adapter evidence)
**Access layer assumed:** [ADR-0055](adr/0055-vesma-mcp-sdk2-ratification.md) (the MCP plane IS the contract) + [ADR-0052](adr/0052-seamless-harness-mcp-token-injector.md) (token contour). If a harness cannot reach L0, nothing in this chapter applies yet.

---

## 1. Purpose and the three levels

This chapter defines the **semantic integration contract** between any agent harness
(zcode, VS Code Copilot, Claude Code, a future own vesma harness, plain CLI agents)
and the vesma memory engine — so that plugging a new harness in is a declarative
act, not a re-architecture.

- **L0 — universal access.** HTTP MCP + REST + token contour (ADR-0052/ADR-0055).
  Already harness-neutral; this chapter adds nothing to it.
- **L1 — the integration-events contract (this document).** A harness-neutral
  taxonomy of six semantic integration events, three transports per event, a
  degradation ladder that changes transport but never function, capability
  declarations, and one admission checklist for adapters and observers.
- **L2 — thin per-harness adapters.** Declarative adapters that map a harness's
  native mechanisms onto L1 events. Adapters carry **capability flags** in their
  declaration. Enrichment (vendor-specific accelerators: extra hook events,
  env caps, output rewriting) is a property of an adapter, **not a tier** — it
  never gates conformance.

The chapter lives in `docs/project/` of the vesma repo — NOT in the vesma-specs
mirror (mirrors drift; 2026-12-15 committee decision). The user-facing docs get a
short pointer, not a copy.

## 2. The product promise: full function without automation

**Full memory function is available on ANY harness.** The instruction-driven
baseline (the model calls the memory tools itself, following the G1–G4 gate
discipline) passes on a harness with zero hooks and zero plugins. What is NOT
promised is *automation*: auto-assemble, auto-capture, auto-archive are
**enrichment** — accelerators that reduce friction, never dependencies.

Concretely:

| Harness shape | Memory function | Automation |
|---|---|---|
| full-hooks tier (§9) | full | automatic on all six events |
| partial tier | full | automatic where events exist; instructions elsewhere |
| instructions-only tier | full | none; all six events served by the instruction pull |

A conformance claim that requires automation is invalid by definition.

## 3. Event taxonomy — six semantic events

Events are semantic (they describe *what integration moment happened*), never
vendor-native (they never name a vendor's hook type). The mapping from a
harness's native mechanisms to these events belongs to the L2 adapter.

**MUST events** — the minimum an integration must be able to serve (by any of
the three transports, §5):

### 3.1 `pre-model-assemble` (MUST; gate G0a)

Before a model call, the assembled memory context is delivered to the model
window. Vesma surface: `vesma_assemble_context` (MCP) / `POST /context/assemble`
(REST; live on :8787). Interactive budget: ≤300 ms end-to-end (W6a evidence base;
per-event budget refinement is an open point, §11). Fail behavior: the agent
turn proceeds without the block — **fail-open on the agent-turn path, loudly**
(§8); secret scan inside assembly stays fail-closed.

### 3.2 `post-tool-capture` (MUST)

After a tool call, the output is captured into memory with zero data loss
(compress-with-retrieval marker or direct add). Vesma surfaces:
`vesma_hooks(action="post_tool_call")`, `vesma_compress`, `vesma_context_rewrite`,
`vesma_add`. Invariants of the capture path: secret scan fail-closed before any
content is issued; redaction counts surfaced (63-redaction practice).

### 3.3 `stop-checkpoint` (MUST; gate G3)

At a session boundary (turn end, task closure, rotation), the session context is
checkpointed: goals / completed / in-progress / decisions. Vesma surface:
`vesma_save_context`. Loss semantics without automation: the checkpoint interval
is the unit of potential loss; the instruction baseline makes the interval
explicit (every ~5 turns and at closure).

**SHOULD events** — served when the harness makes the moment reachable; absence
degrades transport, not function:

### 3.4 `session-start` (SHOULD; gate G1)

At session bootstrap, recent context is recalled and surfaced (≤4-line header).
Vesma surfaces: `vesma_recall_context`, `vesma_hooks(action="on_session_start")`.

### 3.5 `pre-compaction-archive` (SHOULD; ADR-0018 line)

Before the harness compacts/rewrites its working context, the replaced block is
archived losslessly (append-over-rewrite discipline). Vesma surfaces:
`vesma_context_rewrite`, `vesma_save_context`. Degradation ladder example
(ratified): pre-compaction event missing → periodic `stop-checkpoint` instead;
the loss window equals the checkpoint interval.

### 3.6 `usage-report` (SHOULD; gate G0b)

After the model answers, how an injected block was used is reported back (the
usage loop closure). Vesma surface: `vesma_usage_report`. An empty report is a
legitimate report; the loop must never block the answer.

## 4. The product promise restated per event (degradation ≠ amputation)

Owner amendment, 2026-12-15, ratified by the chair: **"degradation ≠ castration
— full function on any harness; where hooks are missing, vesma implements its
own."** Absence of a native event source changes the **transport** of an event,
never removes the event. The ladder in §5 is an ORDER of preference, not a
shortening of function.

## 5. Transport ladder — three transports per event

Every event names three transports, in preference order. An integration picks
the first transport the harness supports; the others define degradation and
conformance evidence.

| # | Transport | What it is | Delivered by |
|---|---|---|---|
| T1 | **native-hook adapter** | the harness fires the moment natively; a thin L2 adapter maps it to the L1 event | harness hook/plugin → REST/MCP call |
| T2 | **vesma-observer** | vesma implements the event itself: a sidecar that tails the harness's own artifacts (transcripts, journals) and/or **writes into the harness's natively auto-loaded memory files** (MEMORY.md / CLAUDE.md / instructions class — the auto-load IS the delivery channel, no hooks needed) | vesma sidecar process |
| T3 | **instructions-pull** | the floor: the model performs the event per standing instructions (G1–G4) | the agent itself, via MCP/REST |

Per-event notes:

- `pre-model-assemble`: T1 = hook → `POST /context/assemble` (≤300 ms budget);
  T2 = assembled content written to the harness's auto-loaded memory file
  (delivery without injection); T3 = the model calls
  `vesma_assemble_context` per gate G0a.
- `stop-checkpoint`: T1 = Stop-class hook → `vesma_save_context`; T2 = sidecar
  tails the transcript for session boundaries; T3 = G3 discipline.
- `post-tool-capture`: T1 = PostToolUse-class hook; T2 = sidecar tail on
  transcript/journal growth; T3 = the model compresses/adds per instructions.
- `pre-compaction-archive`: T1 = pre-compaction hook (exists in some harnesses
  only); T2/T3 = periodic stop-checkpoint substitutes; loss window = checkpoint
  interval.
- `session-start` / `usage-report`: T1 = native events where they exist; T3 =
  G1 / G0b discipline.

**Loud degradation rule:** transports degrade LOUDLY — a client-side counter
and the server-side counter form a pair (B1.3 mechanics); a growing gap is a
visible degradation signal, never silence (the 2026-11-30 silent death of
auto-collect is the precedent this rule exists for). Security gates
(secret scan, mint protection) keep refusing **fail-closed** on every
transport; the rule is: *transport degrades loudly, security gates refuse,
nothing is ever silently absent*.

## 6. Capability declarations

Adapter and observer capabilities are **declared, not probed**. A harness's
integration is described by a declarative manifest in the `components.d`
family pattern (`vesma.component/v1`-style strict validation; drop-in
directory; no runtime probing of the harness — probing was explicitly rejected,
2026-12-15). The declaration carries:

- harness identity slug (§7) and adapter version;
- the six events, each with its transport (T1/T2/T3) and, for T1, the native
  source name;
- capability flags for enrichment (e.g. `output-rewrite`, `env-caps`,
  `extra-events`) — each flag MUST have a kill-switch (§8);
- conformance tier claim (§9).

A capability flag without a kill-switch is a conformance failure.

## 7. Identity rules

- **One agent slug per harness.** A shared slug breaks session→agent binding,
  trails, alarms and attribution (ratified 2026-12-15; the `agent:` namespace is
  minted server-side from the token per ADR-0050).
- **Strict on write, lax on read.** Cross-harness reads are safe; cross-harness
  writes are refused (attribution layer decision, 2026-12-14 committee).
- Session ids are per-harness; a session binds to exactly one agent slug
  (first writer wins).

## 8. Admission checklist — the trusted-boundary gate

Any NEW adapter, observer, or capability enters only through this checklist
(mini-threat-model + change-control; precedent: the CodeMode sandbox review,
2026-12-01). The zcode adapter (W6a line) passed this shape and is the reference
conforming adapter.

MUST invariants (adapters and observers alike):

1. **Token per call, from a 0600 file** (ADR-0052 contour). No token in code,
   argv, logs, or environment dumps.
2. **Content-free logs.** Adapter/observer logs carry event names, counters,
   durations — never memory content or prompt text.
3. **Server = single enforcement point.** Filtering, status gating, secret
   scanning and mint protection live in the server (IPC-bridge pattern); the
   adapter is a dumb pipe.
4. **Agent-turn path fail-open, loudly** (counter pairs, §5); **security
   surfaces fail-closed**, always.
5. **Liveness evidence.** "The file/config is in place" is not evidence; a live
   probe (a fired event recorded end-to-end) is. (Precedent: the hook arrays
   silently ignored due to config nesting, found 2026-12-15 — see W6a stage-1.)

Enrichment invariants (per capability flag):

6. Vesma's secret scan runs **before** any vendor-adjacent display window,
   fail-closed ("we trust the vendor to deliver, not to sanitize").
7. Vendor + capability + version are logged on every enrichment path.
8. Per-capability **kill-switch**; flipping it must not require reinstall.

Observers (T2) additionally:

9. Read-only against the harness's own artifacts; write access only to the
   vesma store and to the harness's designated auto-loaded memory files
   (declared per-capability, §6).
10. Own mini-threat-model at admission; re-review on capability change.

The six-event own implementation note: a future **vesma own harness natively
implements all six events** (T1-class sources built in) — the admission
checklist doubles as its design requirements (§10).

## 9. Conformance (W5 audit integration)

The W5 audit-methodology line gains a first-class metric: the **harness×event
matrix** with present/liveness columns, plus a per-harness tier:

- **full-hooks** — all six events at T1;
- **partial** — some events at T1/T2;
- **instructions-only** — all events at T3; full function, zero automation.

Adoption claims bind to tiers; a liveness probe is mandatory for any "present"
cell (the 2026-11-30 auto-collect death: config present, function dead —
"file on site" ≠ "works"). Conformance runs inside `scripts/audit` once the W5
wave lands (open point, §11).

## 10. Design requirements for the vesma own harness (owner directive 2026-12-15)

The own-harness platform, when built, takes this chapter as its assignment:

- natively implements all six events (the observer surrogates become
  unnecessary by construction);
- satisfies §8 by design: token contour 0600 per call, content-free logs,
  fail-open+loud on the agent-turn path, fail-closed on security gates,
  capability declarations without runtime probing, mini-threat-model for every
  new trusted surface.

## 11. Open points register

| # | Point | Owner | Unblocks |
|---|---|---|---|
| 1 | Per-event latency budgets beyond the ≤300 ms pre-model evidence | W6a wiring wave | budget column in §3 |
| 2 | Observer sidecar spec (T2 mechanics: tail formats, memory-file write-back rules) + its mini-threat-model | next wave, via change-control (§8.10) | T2 conformance evidence |
| 3 | Conformance tooling in `scripts/audit` (matrix generation, liveness probes) | W5 wave | §9 automation |

## 12. Rejected alternatives (2026-12-15 committee)

- an "enrichment tier" (enrichment is a flag property, not a tier);
- hosting L1 in the vesma-specs mirror (mirrors drift);
- runtime probing of harness capabilities (declaration only);
- a shared agent slug across harnesses;
- a second admission register beside the ADR-0034 line.

## 13. References

- Architectural Committee 2026-12-15 "Vendor-neutral memory integration
  specification" (second convocation; decision memory cards `831ae602`,
  owner amendment `0c73fad0`, own-harness directive `e8be2542`; superseded
  queue card `a94ba044`).
- [ADR-0034](adr/0034-memory-engine-switch-protocol.md) — own-protocol line and
  the admission register verbs this chapter joins.
- [ADR-0052](adr/0052-seamless-harness-mcp-token-injector.md) — token contour.
- [ADR-0055](adr/0055-vesma-mcp-sdk2-ratification.md) — MCP plane as contract.
- W6a zcode spike kit — `handoff/vesma-w6a-hook-spike-kit-20261214.md`.
- Vendor follow-up (enrichment request, owner-sent):
  `handoff/vesma-vendor-followup-comment-body-20261215.md`.
