# ADR-0054: End-to-End Logging Architecture and Log Metrics

- **Status:** Accepted — 2026-12-11 (Architectural Committee verdict; owner directive of 2026-12-11)
- **Implementation:** branch `feat/logging-architecture`, worktree `wt/logging-arch`, spec `handoff/vesma-logging-architecture-spec-20261211.md`
- **Number:** `0054` reserved against `origin/main` `a664d02` (max existing ADR-0053; no race, verified 2026-12-11)

## Context

Vesma logging rests on existing anchors: the logsink grammar of §3.4, `SYSLOG_IDENTIFIER` identification, and `secrets_detector` — the single sanitizing detector (10 MB × 3 sizing). Two prior decisions bind this ADR: the v2 CLI topology (`vesma logs` = traces) must not break, and each child's EXACTLY ONE logsink mode must survive.

Practice exposes the gaps: core records land twice (console + file), operators cannot read core/journal/hook streams in one command, retention is implicit, DEBUG evidence dies with the process. The owner's directive of 2026-12-11: one end-to-end logging architecture over the existing anchors — no new daemon, no second logging system.

## Decision

Five nodes, all built on the anchors above.

### 1. Consolidation — `vesma service logs --source=core|journal|hooks|all`

NAME is optional; `vesma logs` (traces) is untouched.

### 2. Retention

Default 14 days, hard cap 90 days (= metrics TTL). Cleanup runs in the service cycle; the CLI never deletes. Only the active generation follows the layout. The sweeper counts entries it could not remove (fail-loud counter). Files pinned 0600.

### 3. Masking — a choke on every sink

Masking-Formatter on file and console sinks; choke on the supervisor forward `emit_child_forward`; choke inside the logsink (§3.4) and `HistoryJournal` — a two-level scheme. Dual failure semantics: detector import failure refuses the sink's start; a runtime masking error emits a placeholder plus a counter bump — a raw record is never written. Fast-mode exists only inside `secrets_detector`. Console masked = file masked. Default-on only after the p99 benchmark and the false-positive measurement pass.

### 4. Merge without dedup

The core double-write is removed at the source: `serve` under non-TTY stderr mutes the console sink; core writes to file only. The two sets are disjoint, so merged output needs no dedup logic.

### 5. DEBUG is persistent

Explicit operator opt-in; DEBUG goes to a 0600 file; the masking choke is level-independent and the DEBUG token is pinned. Revision trigger: any DEBUG-class leak incident reopens this node.

## Binding conditions (committee list а–ж)

- **a.** The forward choke (`emit_child_forward`) ships in v1.
- **b.** p99 + false-positive measurements precede masking default-on.
- **c.** The M5 floor (ADR-0053) is non-disableable.
- **d.** Component map `Settings.logging.components`: fail-fast on unknown `vesma.*` names, warn on third-party; defaults `uvicorn.access=WARNING`, `httpx=WARNING`, `urllib3=WARNING`; WARNING floor for sandbox, IPC-bridge, security components.
- **e.** Hooks contract, three points: fixed record format; durability only via `POST /signals`; registry `hooks_ledgers`.
- **f.** Log↔metric correlation only via random ids + HMAC fingerprints; request-id in metric labels is forbidden; metrics stay low-cardinality: `vesma_log_records_total{component,level,source}`.

## Consequences

**Positive.** One command covers all streams; retention is bounded and enforced in-service; masking covers every sink by construction; merge stays order-based with no dedup heuristics; DEBUG forensics survive restarts.

**Negative.** Masking costs p99 latency until measured (condition b); the component map adds a fail-fast config surface to maintain; persistent DEBUG widens the sensitive-data surface, compensated by 0600 plus the level-independent choke.

**Neutral.** `vesma logs` traces untouched; children keep exactly one logsink mode; no new process, port, or dependency.

## Alternatives considered

| Alternative | Why rejected |
|---|---|
| `--source` flag on `vesma logs` | breaks the v2 topology (`vesma logs` = traces) |
| New top-level CLI verb | redundant next to `vesma service logs`; topology churn for nothing |
| Write-time duplication of core records | keeps the double-write; forces dedup at merge |
| Hash-based dedup at merge | fragile under masking edits and clock skew |
| JSON-only everywhere | loses console readability; the journal is already structured |
| Second, cheaper detector | two truth sources drift; the single-detector rule is binding |
| Central logging daemon | new trust boundary and lifecycle; banned by the owner directive |
| Per-component log files | retention/layout explosion; breaks EXACTLY ONE mode |
| `logrotate.d` | external dependency; cleanup belongs to the service cycle |
| Non-persistent DEBUG | loses post-incident forensics — defeats node 5 |
| Retention 90 days as default | the 14-day default bounds storage; 90 stays as the ceiling |

## References

- ADR-0053 — M5-class CodeMode boundary (the M5 floor, condition c).
- ADR-0026 — born-final metrics (TTL alignment, node 2).
- ADR-0020 — family registry.
- Architectural Committee protocol and architecture contract, session 2026-12-11 "logging architecture" — team-local references (GCW architectural-committee records), not repository paths.
- Task card `e597cca0`; session tail `13446666` — team-local references.
- Specification: `handoff/vesma-logging-architecture-spec-20261211.md`.

---
Source: committee protocol + contract of 2026-12-11; authored by GCW Tech Writer from the ratified verdict; the committee chair commits after review.
