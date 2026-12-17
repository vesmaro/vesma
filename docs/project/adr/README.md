# Architecture Decision Records

*Historical artifact — English only.*

This directory contains the architectural decisions for Vesma, recorded as
ADRs (Architecture Decision Records) following the
[Michael Nygard lightweight template](https://github.com/joelparkerhenderson/architecture_decision_records).

## When to write an ADR

- Choosing among multiple viable options for a structural decision.
- Changing a previously-recorded decision (write a new ADR that **supersedes**
  the old; do not edit history).
- The decision will affect future teammates who didn't see the discussion.

Do **not** write an ADR for trivial choices, project conventions already
documented elsewhere, or anything that fits in a code comment.

## Status legend

- **Proposed**: under discussion, no consensus yet.
- **Accepted**: in force on `main`.
- **Accepted (with conditions)**: in force, but bound to explicit conditions
  (e.g. a pre-registered experiment or an owner green-light must precede a
  named phase).
- **Deprecated**: still on disk, but no longer guiding current decisions.
- **Superseded by ADR-NNNN**: replaced by a later decision; kept for context.

## Index

| ADR | Title | Status | Date |
|---|---|---|---|
| [0001](0001-fork-from-ai-brain.md) | Fork ai-brain into a standalone Vesma product | Accepted | 2026-05-15 |
| [0002](0002-gcw-tag-contract-strict-by-default.md) | Vesma tag contract is strict by default at the MCP layer | Accepted | 2026-05-15 |
| [0003](0003-knowledge-pipeline-vector-gating.md) | Knowledge Pipeline: gate vector indexing on `status="published"` | Accepted | 2026-05-15 |
| [0004](0004-context-filter-mandatory-v1.md) | Context Filter is a mandatory v1 feature (raw + clean dual storage) | Accepted | 2026-05-15 |
| [0005](0005-cache-center-deferred-to-v2.md) | Cache Center is deferred to v2 (idempotency from M5 covers v1) | Accepted | 2026-05-15 |
| [0006](0006-local-onnx-embeddings.md) | Use local ONNX embeddings (privacy + offline by default) | Accepted | 2026-05-15 |
| [0007](0007-a2a-sessions-api-v1.md) | A2A Sessions API: 5 minimal endpoints with summary-mode default | Accepted | 2026-06-15 |
| [0008](0008-sql-injection-via-fstring.md) | SQL injection via f-string is fixed via whitelisted dispatch (M15) | Accepted | 2026-06-15 |
| [0009](0009-ssrf-guard-in-ingest-url.md) | SSRF guard at the `mnemos_ingest_url` boundary | Accepted | 2026-06-15 |
| [0010](0010-fallback-isolation-from-gcw.md) | GCW A2A is a "best-effort, not a hard dependency" backend | Accepted | 2026-06-15 |
| [0011](0011-mypy-strict-is-real-strict.md) | `mypy --strict` is the production-readiness gate, not a check-the-box lint | Accepted | 2026-06-15 |
| [0012](0012-ipv6-ssrf-gap.md) | Fix IPv6 SSRF gap in `_validate_url` (M15) | Accepted | 2026-06-15 |
| [0013](0013-production-hardening-m15.md) | M15 production hardening is the gate to declaring v1 "done" | Accepted | 2026-06-15 |
| [0014](0014-api-auth-threat-model.md) | API authentication & TOTP 2FA — threat model | Accepted | 2026-06-17 |
| [0016](0016-federation-threat-model.md) | Federation threat model | Accepted | 2026-07-21 |
| [0017](0017-memory-system-evolution-roadmap.md) | Memory System Evolution Roadmap | Accepted | 2026-08-21 |
| [0018](0018-context-rewrite-ltm-bridge.md) | Context Rewrite and LTM Bridge | Accepted | 2026-08-22 |
| [0019](0019-optimistic-publication-async-refinement.md) | Optimistic Publication with Async Refinement | Accepted | 2026-08-29 |
| [0020](0020-benchmark-framework.md) | Memory Benchmark Framework | Accepted | 2026-08-30 |
| [0021](0021-nano-model-track.md) | Nano-Model Track (bundled embedder and refiner) | Accepted | 2026-08-31 |
| [0022](0022-licensing-foundation.md) | Licensing Foundation (Apache-2.0 core, open-core monetization, FSL triggers) | Accepted | 2026-09-03 |
| [0023](0023-mcp-core-dependency.md) | MCP SDK moves into core dependencies (`mcp>=2.0,<3.0`) | Accepted | 2026-09-06 |
| [0024](0024-unified-harness-connection.md) | Unified harness connection via `vesma connect` over a harness-profile registry | Accepted | 2026-09-06 |
| [0025](0025-memory-meta-level-lanes.md) | Memory meta-level: retrieval lanes and area manifests (experiment precedes implementation; brain metaphor = narrative only) | Lanes leg FALSIFIED (ratified 2026-09-14); acceptance superseded for the lanes leg | 2026-09-08 |
| [0026](0026-memory-value-observability.md) | Memory-value observability: passive metrics sidecar + S5 replay stand + F8 metric family | Accepted (with conditions) | 2026-09-09 |
| [0027](0027-multi-context-memory.md) | Multi-context memory: compose existing context levels now; task primitive behind a pre-registered experiment gate | Accepted; Phase-2 decision appended 2026-09-28 (F1 PASS + owner arbitration — addendum §A) | 2026-09-14 |
| [0028](0028-cache-contract.md) | Cache contract: prefix-stable content supply, tail discipline, and the harness boundary | Accepted | 2026-09-14 |
| [0029](0029-search-v2-query-semantics.md) | Search v2 query semantics: per-token prefix AND, soft project fallback, graph leg, embedding_id stamp | Accepted | 2026-09-15 |
| [0030](0030-memory-graph-self-fueling.md) | Memory Graph — the self-fueling graph (search graph line continuation) | Accepted; A0-review appended 2026-09-28 (gate re-baseline edges/post-A0-write ≥ 0.5 + S1/S2 — addendum §B) | 2026-09-15 |
| [0031](0031-rebrand-mnemos-to-vesmaro.md) | Rebrand — mnemos → vesmaro (additive dual-prefix; legacy retires in 6.0) | Accepted | 2026-09-15 |
| [0032](0032-project-graph.md) | Project graph as memory — sidecar `code_graph.db`, memory-first, waves PG-0..PG-3 behind gates | Accepted (with conditions — owner green-light per wave) | 2026-09-28 |
| [0033](0033-vesma-harness-layer.md) | Harness memory layer — owned by vesma, delivered via `vesma integration` | Accepted (conditional — two security-major merge gates) | 2026-10-01 |
| [0034](0034-memory-engine-switch-protocol.md) | Memory-engine switch protocol — open vendor-neutral spec, reference implementation in vesma | Accepted (conditional — spec extraction gated by adoption; B1–B4 blocking controls) | 2026-10-01 |
| [0035](0035-native-awareness-delivery.md) | Native awareness delivery — doorbell-heartbeat on every MCP response | Accepted (conditional) | 2026-10-01 |
| [0036](0036-native-situational-awareness-canon.md) | Native situational awareness — canon, roster, and cortex integration (the E/C/R/X/S frame; extends ADR-0035, does not supersede it) | Accepted (conditional — 4 security clauses in PR #489; canary after a 1–2-week shadow soak) | 2026-10-05 |
| [0037](0037-lineage-marks-engine-attachment-points.md) | lineage_marks — engine attachment points for the ratified canon schema (labeling-policy v1.1 §8.3; wiring plan + three canon↔engine divergences) | Proposed (owner ratification gate; doc-only) | 2026-10-06 |
| [0038](0038-pg1-graph-walk.md) | PG-1 two-level graph walk — one walker, a separate `walk` section, work caps (extends ADR-0032; slices M1–M3) | Accepted (9 binding conditions) | 2026-10-06 |
| [0042](0042-eyes-memory-transport.md) | vesma-eyes → memory transport: B-shim (gRPC-bidi proxy in mesh → kernel loopback); 8788 is a transitional leg, de-commissioned on B-shim acceptance (extends ADR-0014/0021/0025) | Accepted (5 binding conditions; phase A-then-B) | 2026-10-06 |
| [0043](0043-awareness-machine-liveness.md) | Awareness machine-wide liveness — `scope="machine"` on `vesma_awareness`; «live» = a store write within window N=15 min; advisory-only, presence-not-lock; honest coverage marker; phases 5.6.x flag default-off → 5.7 exposure; OS-signals deferred with 5 Security conditions (extends ADR-0035/0036) | Accepted (ACCEPT WITH CONDITIONS — 6 binding conditions) | 2026-10-06 |
| [0044](0044-store-migration.md) | Store migration — the 5.x → 6.0 store mover `vesma migrate-store` (explicit-only, dry-run default, snapshot gate, quiesce, verification, SAFER-variant deviations flagged for the ADR) | Accepted (cascade ACCEPT-AFTER-FIX 2026-10-07) | 2026-10-08 |
| [0045](0045-dual-profile-fhs-layout.md) | Dual-profile installation — self-contained user profile (`~/.vesma`), FHS system profile (`install --system`, exact-inverse uninstall), one declarative FHS manifest (layout v2; v1.5 installs pinned, production mover deferred on owner's word) | Accepted | 2026-10-21 |
| [0046](0046-memory-deletion-tombstone.md) | Memory deletion — tombstone Stage 1: terminal `tombstoned` workflow state, dual read/write chokepoints with fail-closed filtering, owner-only delete surfaces (CLI + REST, no MCP tool), hash-chained append-only deletion journal (Stage 2 hard purge gated, out of scope) | Accepted (ArchCom 2026-10-18; Stage 1 spec amended 2026-10-20; implemented) | 2026-10-20 |
| [0047](0047-migrate-store-system-target.md) | `migrate-store --target=system` — the system-target contract (C1–C15): manifest-resolved target, store-only cargo, conffile `.migrated-<ts>`, manifest-role ownership, piecewise publish with rollback, read-only source, triple target quiesce, C8 verification strengthenings, C13 activation gate (soak + owner's word; ADR-0045 Decision 9) | Accepted (ArchCom 2026-10-22; all positions ACCEPT-with-amendments; implemented, apply gated) | 2026-10-22 |
| [0048](0048-installer-lane-code-plane-usrlocal.md) | Installer-lane code plane — `/usr/local` (`/usr/local/lib/vesma` venv trees, `/usr/local/share/vesma` static, `/usr/local/lib/sysusers.d/vesma.conf`; FHS admin-software canon, ostree `/usr/local → var/usrlocal` persistence; per-lane shipped manifests — the future rpm lane keeps `/usr/lib/vesma`; typed EROFS refusal with the atomic remediation, card 151a55ff) | Accepted (owner ratification 2026-10-27) | 2026-10-27 |
| [0049](0049-multi-instance-store-architecture.md) | Multi-instance store architecture — an instance is the pair (store-home, endpoint); ONE instance by default, multiplicity is explicit opt-in orchestrated by the launch layer (no supervisor in the daemon); three locks gate multiplicity (per-home flock + user_version ×8 + mover parity, shadow isolation contract v2, instance-id in the control/API plane); waves 0–3 | Accepted (ArchCom 2026-10-27; ship without any lock forbidden) | 2026-10-27 |
| [0050](0050-mcp-plane.md) | MCP plane — streamable-HTTP `/mcp` endpoint in the core (Ф1) evolving to a component front (Ф2); per-connection agent-token auth with NO loopback-trust inheritance, core-side scoping per request; harness isolation by identity/data/quota axes, not processes (Ф3 rejected); `published_only` cross-read default; W1–W5 waves, stdio-bridge contract-only in W1 | Ratified (owner «Погнали» + заочный ArchCom 2026-10-31, ACCEPT-with-conditions ×2) | 2026-10-31 |
| [0051](0051-degraded-mode-store-resilience.md) | Degraded mode & store resilience — spool (append-only JSONL, hash-chain, 0600, per-identity, global op-id), state machine HEALTHY→DEGRADED→REPLAY/BLOCKED_WRITES, verified replay (re-authz, superseded rule, secret-scan at ingest AND replay, never-weaker), mandatory TTL (default 7d) with write-block/stale-reads, signage matrix incl. an out-of-machine notify channel; spool lives on the Ф2 front (W2) | Ratified (spec v2 §7 + ArchCom 2026-10-31 ACCEPT-with-conditions; owner plan approval incl. ВО-3 counter-proposal) | 2026-11-02 |
| [0052](0052-seamless-harness-mcp-token-injector.md) | Seamless harness MCP access — the token-injector proxy: a loopback, MCP-blind, stdlib proxy that re-reads the agent token file PER REQUEST and injects one fresh Bearer toward the core (proxy-secret listener; strip-then-inject; SSE chunk-passthrough; rate/conn caps; fail-closed 503); rotation invariant «overlap = time layer, 401-retry-once = code layer, both mandatory»; repo form = canonical module + pytest packaging + DR-26 + unitgen form (`vesma service injector-unit`); live host-local deployment unchanged until its next update | Accepted (ArchCom 2026-11-06 consensus 3/3; Phase 0 host-local 2026-11-06, Phase 1 repo wave 2026-11-08) | 2026-11-08 |
| [0053](0053-codemode-trust-boundary-output-interception.md) | CodeMode trust boundary — output interception via `post_tool_call` (B) ships now behind the proven PostToolUse hook gate; console-in-cage (A) deferred behind the rights/access design wave (container tool-class cages, RBAC per-MCP/per-tool, network as a separate policy axis); third-party MCP out of the cage; sandbox bans ratified (`--share-net` never, creds never in cage, explicit workspace bind list, allowlist only via mini-threat-model); CCR store retention TTL 30 days + journaled retrieve | Accepted (with conditions) (ArchCom 2026-12-04 consensus 4/4; owner ratified same evening; gate-0 closed: PostToolUse proven in harness bundle + live probe 9/9) | 2026-12-04 |
| [0054](0054-logging-architecture.md) | End-to-end logging architecture — a masking choke on every sink, the consolidated `service logs --source` view, per-component levels, retention | Accepted (ArchCom ACCEPT WITH CONDITIONS, card e597cca0, owner directive 2026-12-11) | 2026-12-13 |
| [0055](0055-vesma-mcp-sdk2-ratification.md) | Ratification of the MCP SDK 2.x floor for vesma-server — the executed migration ratified as canon (`mcp>=2.2,<3.0` since the same-day amendment: 2.0/2.1 carry five CVEs fixed in 2.2.0; an advisory with a fix moves the floor), the hardening package W1 (CI floor leg with the `uv pip check` consistency guard + CLEAN audit) and W2 (the tools/call wire guard: unknown tool → isError, CWE-209 pins, escape-band pin) | Accepted (conditional) (ArchCom 2026-12-14 ACCEPT conditional; amended same day by the owner's directive; W1+W2 executed via PR #539) | 2026-12-14 |
| [0056](0056-tools-effectiveness-audit-methodology.md) | Tools-effectiveness audit methodology — the ratified repeatable audit contract: read-only `scripts/audit/tools_effectiveness_audit.py` (follow-up wave; 4 adapters incl. sqlite `Connection.backup()` snapshots, harness `tool_usage` blind zone since 2026-11-30), outcome taxonomy (tech-success / useful / empty / never-called; useful = structural, not semantic), verdict exit codes 0/1/2, thresholds (per-tool tech-success <85% at n≥20, main-session gate adoption <80%, CCR <2%, context-filter median reduction <5%), quarterly cadence + owner demand + auto-triggers, anti-goals (no content recording, no realtime alerting), prerequisite gap R13 before the repeat; baseline appendix 2026-12-14 (all 42 tools) | Accepted (ArchCom 2026-12-14; decision `149def1f-a33e-4234-921e-ae748233bbe1` in the vesma store) | 2026-12-14 |
| [0057](0057-integration-events-l1.md) | L1 integration events — the harness-neutral memory integration contract (spec `docs/project/integration-events-l1.md`): three levels (L0 access / L1 contract / L2 declarative adapters with capability flags — enrichment is a flag property, not a tier), six semantic events (MUST: pre-model-assemble, post-tool-capture, stop-checkpoint; SHOULD: session-start, pre-compaction-archive, usage-report), the three-transport degradation ladder (native-hook adapter → vesma-observer → instructions-pull; "degradation ≠ castration" — the ladder changes transport, never function), declared capabilities in the components.d family with kill-switches and no runtime probing, one agent slug per harness (strict write / lax read), the §8 admission checklist as the trusted-boundary gate, conformance via the harness×event matrix with mandatory liveness probes (tiers full-hooks / partial / instructions-only) | Accepted (with conditions) (ArchCom 2026-12-15; Product Architect recommend, Senior Security conditional; §8 gate on every new adapter/observer/capability; open points register open) | 2026-12-15 |

## Themes

**Process / fork** (0001): how Vesma came to be.

**Contract / schema** (0002): how Vesma and GCW agree on data shape.

**Pipeline / data flow** (0003, 0004, 0005, 0006): how knowledge moves through
Vesma — vector gating, context filter, cache deferral, embedding choice.

**External surface** (0007, 0009, 0010, 0012): what Vesma exposes to GCW
(A2A API), to URL ingestion (SSRF guard), and how it tolerates being down
(fallback isolation). 0012 is a tightening of 0009 discovered during M15.

**Quality / hardening** (0008, 0011, 0013): how Vesma earns "production-ready"
— SQL safety, type strictness, M15 as a gate.

## Conventions

- Filenames: `NNNN-short-kebab-case-title.md`, zero-padded.
- Status changes are appended, not in-place mutations.
- "Accepted" requires the deciders listed; consensus or named owner.
- An ADR is only as good as its **Alternatives considered** section — write it.

## Cross-references

- `tasks/AUDIT.md` — current state of the codebase (input to many ADRs).
- `tasks/tech-lead/TL-001-coordination.md` — coordination across the work that
  produced several of these decisions.
- `docs/en/architecture/overview.md` — system architecture; ADRs explain the *why*, this
  document explains the *what*.
- `docs/en/admin/security.md` — threat model; ADR-0009 and 0012 are the SSRF decisions.
