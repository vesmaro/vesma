# HIM SEAM: `plugin-sync heal` — the vesma R4 contract, generalized into the hub's plugin mechanism (R1–R3)

**Status:** Seam document — informational for the hub leg (agent-plugins).
No implementation of `plugin-sync heal` lives in this repository; this file
contracts expectations, not code. Updated 2026-12-23 for the hub/vesma
responsibility split (owner word 2026-12-23): the hub owns the general
mechanism for **all** plugins (R1–R3); vesma keeps its system overlay (R4).
Pin refreshed 2027-01-02 to hub `vesmaro/agent-plugins` `v0.6.0` (board card
`431d0c9c`).
**Owner:** vesma leg (this repository) — Phase 2 self-heal, plan line VESMA-R3.
**Consumer:** agent-plugins hub leg — the `plugin-sync` audit/heal executor.
**Contract basis:** Architectural Committee contract of 2026-12-18,
"Integration matrix (HIM) + installation self-heal", v1.1 — accepted,
conditional on the §4 phase gates, owner amendments A1–A4 binding.
Bare `§n` references below point to that contract; `ADR-0003 §n` points to
the hub decision record named next.
**Generalization basis:** hub ADR-0003 — `docs/adr/0003-entity-binding-precedence-selfheal.md`
in the agent-plugins repository (PR #35, **merged** `19cd2a9`, L1-accepted
2026-12-23): entity↔plugin binding (R1), private-over-shared precedence (R2),
audit/heal for any plugin and all kinds (R3). Waves A/B/C landed and accepted.
**Companion:** hub-side decision record `docs/adr/0002-him-matrix-selfheal.md`
in the `vesmaro/agent-plugins` hub repository; reference implementation
`tools/plugin-sync` in the same repository (**current pin:** hub
`vesmaro/agent-plugins` released tag `v0.6.0`, commit
`7f647f2d8c8dd3e63df88ca8e4f1201e4a12e087`, identical on `main` base
`714276b53d7d81802204d730bcb21d7ed7029986`; mode `100755`; git blob
`39295cc97a03d0bb56751000b96ad7730c79d381`; sha256
`b6cda7ced97d43686febb655ff198f535f07d10d77442ded4ac6b646a94182d8`, verified
against the offline git objects at both `v0.6.0` and `714276b5…`, refreshed
2027-01-02 per board card `431d0c9c`).
*Historical pin provenance:* contract-time build `0d672aea` (broke on Python
3.14.4 argparse `SUPPRESS`) → re-vendored to hub `edd11ff` / sha256
`82dbb018…c5fb` in the 6.23.6 train → superseded by hub `19cd2a9`
(`19cd2a90a9a2555f76a92afe8ddc823164eab2c5`, then `Korrnals/agent-plugins`
`v0.1.0` carrying ADR-0003 waves R1–R3; blob
`0c38ef1d94e8fadc52ae4503a8ac74f35c1e6b24`; sha256
`4d1c0aa594ea7d449cda201db26c2ed8b9c47d61da291b5cfd8ddd291badeb3c`) in the
6.24.0 train → superseded by the current `vesmaro/agent-plugins` `v0.6.0` pin
above (covers hub org migration, idempotent lifecycle driver `d56df04`, and
the cross-platform wave through `v0.6.0`).

## Why the seam exists

Phase 2 (§4) splits the healer into two executors over one self-heal
contract (§3):

| Leg | Executor | Heals |
|---|---|---|
| vesma | `vesma doctor heal` (dry-run default, explicit `--apply`) | stamped `vesma-*` duplicates on `artifact_surface` skill faces (e.g. `~/.agents/skills`, `~/.copilot/skills`), selected under a presence owning-face carrier |
| hub | `plugin-sync heal` — subject of this document | stamped duplicates inside the carrier's own store layers — `vendor_state` carrier stores the vesma CLI must not touch |

The split follows the `state_class` boundary of §3. Stamped artifacts of
ours are healable on any `artifact_surface`; `vendor_state` stays read-only
for everyone — except the carrier's own maintainer, which may relocate whole
standalone skill directories inside its own stores. When a stamped duplicate
lands inside a carrier store, only the carrier owner can heal it. That is
the `plugin-sync heal` leg: one contract, two executors, one acceptance
gate (§4).

Since 2026-12-23 the hub leg's remit has widened to the general binding,
precedence, and self-heal mechanism for every plugin (ADR-0003); the split
is stated next, and the thirteen R4 expectations are absorbed unchanged.

```mermaid
flowchart LR
    CORE["One heal core — the 13 R4 expectations<br/>mv→verify→auto-rollback · dry-run default<br/>stamped-ours-only · mcp.json excluded · journal · TTL 14d"]
    CORE --> HUB["hub leg (agent-plugins), R1–R3<br/>plugin-sync audit / heal<br/>ALL plugins, all entity kinds"]
    CORE --> VES["vesma leg, R4 overlay<br/>vesma doctor heal + integration detect/doctor/prune<br/>'vesma as a whole', cross-home known_homes"]
```

## Responsibility split: hub mechanism (R1–R3) vs vesma overlay (R4)

Owner word 2026-12-23 (vesma precedence canon `dfdf1396`; task card
`32e58415`; handoff brief `agent-plugins-task-entity-binding-precedence-selfheal.md`):
the entity↔plugin binding and the private-over-shared priority hold for
**all** plugins, and plugins must self-heal. vesma is a whole system and
keeps its own validation/healing overlay; the hub provides the general
mechanism. The observed evidence (vscode-box, 2026-12-23): the `vesma` plugin
bundles 20 skills but the panel attributes 1 — 19 flat user copies in
`~/.agents/skills` shadow the plugin's (bug-pattern `6df91ce3`); 37 GCW
instructions live flat in `~/.copilot/instructions`, bound to no plugin;
`pi` prints collision-warnings and already picks private.

| Concern | Owner | Contract surface |
|---|---|---|
| R1 — manifest declares all entity kinds; composition ships/updates as one whole; UI attribution | hub (agent-plugins) | per-channel manifest + `validate.py` gate 20 (ADR-0003 §1) |
| R2 — private (carrier) > shared-generic > legacy; a collision not favoring private is a defect | hub contracts for all plugins; vesma applies in R4 | ADR-0003 §2 doctrine; HIM `discovery.precedence` |
| R3 — `plugin-sync` audit/heal for any plugin, all kinds | hub (agent-plugins) | `tools/plugin-sync` — `collide_scan()` / `heal_classify_tier_a()` (ADR-0003 §3) |
| R4 — "vesma as a whole": integration detect/doctor/prune over cross-home `known_homes`; `vesma doctor heal` | vesma (this repo) | `src/vesma/cli/integration.py`, `doctor.py`, `healer.py` |

The precedence doctrine is common canon (`dfdf1396`, the owner's Ansible
variable-precedence analogy): the hub contracts it for every plugin, vesma
applies it inside its own overlay (the COLLISION class). The boundary stays
the Phase 2 `state_class` line, and neither leg writes into the other's
journal, backup namespace, or TTL scope.

## The R4 heal core — now the hub's general mechanism (R3)

The thirteen expectations below were contracted for the vesma→hub R4 seam
(Phase 2). ADR-0003 §3 absorbs them **unchanged** into the general
`plugin-sync heal` for every plugin and every entity kind: the semantics are
the core, the scope widens from `vesma-*` skills in one zcode cache to any
installed hub plugin's carried surfaces. They are preserved here verbatim as
the historical R4 contract and the acceptance baseline for the generalization.

| # | Expectation | Required semantics | Basis |
|---|---|---|---|
| 1 | Command surface | A `heal` subcommand in the plugin-sync CLI (subcommand = WHAT; exact flags are the hub leg's choice — see the freeze note below) | §4 Phase 2 |
| 2 | Explicit invocation only | No background runs, no hooks, no healing as a side effect of `install` / `update` / `audit` | §4; §8 A4 |
| 3 | Dry-run default outside interactive | The default pass prints the move plan and mutates nothing; mutations require an explicit apply/override flag | §4 Phase 2 |
| 4 | Move-to-backup engine | Duplicates relocate by atomic rename of whole artifact directories into a timestamped backup directory; `rm` / `rm -rf` of live artifacts never happens | §3; §4 gate |
| 5 | Stamped-ours-only selection | The selection predicate is the ownership stamp (`managed_by` + inline stamp or sidecar) plus the plugin prefix, restricted to `artifact_surface` locations; unstamped, foreign, or user-authored content is never selected; unknown classification fails closed (no `state_class` = `vendor_state`) | §3; §8 A2 |
| 6 | Store-internal depth limit | Inside carrier store directories the mover touches only standalone skill directories — never internal store files | §3 |
| 7 | MCP/config exclusion | `mcp.json` and MCP/config files are excluded entirely — no read-modify-write of any harness config; ownership there stays with the owning channel (installer, G6 merge-write) | §5 |
| 8 | Live-session gate | A live harness/editor process reading the affected surface ⇒ refusal without an explicit override. Process detection lives on the plugin-sync side; the vesma leg has none (process enumeration is forbidden there after incident 5ba7f25e) and relies on this gate | §3; §5 |
| 9 | TOCTOU discipline | Atomic rename of whole directories on one filesystem; re-read of the ownership stamp at the moment of the move; surfaces cached by a live process are marked "verify after restart", never claimed fresh (CWE-367 residual accepted) | §5; §3 |
| 10 | Verify then auto-rollback | Post-heal composite verification (§3); any red leg ⇒ automatic reverse move of the batch out of the backup, a journal entry, and a loud defect — a half-healed surface is never left behind | §3; §4 gate |
| 11 | Append-only operation journal | Per-move records: what moved, from where, to where, checksum; the journal is append-only and is never rewritten | §3; §8 A4 |
| 12 | Backup TTL of 14 days | Timestamped backup directories older than 14 days are removed only inside an explicit healer/audit invocation — never in the background; the purge matches only the hub leg's own namespaced backup directories (name pattern + journal proof) and never touches live surfaces | §8 A4 |
| 13 | Reappearing duplicate = defect | A stamped duplicate reappearing after a heal is a contract defect pointing at the writer that recreated it — not an expected cycle | §4 gate |

**Generalization note (ADR-0003 §3).** The kind-scope of #5/#6 widens from
skills-only to all carried kinds — skills as directories, agents/commands as
inline-stamped files, rules/prompts/hooks as each kind appears in carrier
manifests. The safety semantics (stamped-ours-only, store-internal depth,
`mcp.json` exclusion, live-gate, TOCTOU, journal, TTL, recurrence) do not
change. An artifact without the double ownership proof is never selected —
report-only.

## What the hub now guarantees to all plugins

ADR-0003 (PR #35) generalizes the mechanism beyond vesma:

- **R1 — composition contract.** The per-channel manifest is the source of
  truth and declares the entity kinds it carries (HIM enum: skills, agents,
  prompts, rules, hooks, commands, mcp, plugins; the VS Code `instructions`
  surface maps to `rules`, no new kind). For declaring channels the
  composition-integrity rule (declared↔present) is enforced per channel —
  `validate.py` gate 20 for zcode (bidirectional), gate 19 for qwen
  (dead-declaration), gate 16 for pi (files coverage) — so the composition
  ships as one whole via the ADR-0001 pin-commit release train. A channel
  without a kinds schema (VS Code APv1) contracts composition by directory
  convention; the missing declaration is vendor gap VG-1, never simulated
  with twin files (owner prohibition).
- **R2 — precedence doctrine.** private (carrier) > shared-generic > legacy;
  a name collision resolved against private is a defect state, and shared is
  a fallback only when no carrier serves the harness. The defect classes
  **SHADOWED / STAMP-DRIFT / DUPLICATE** are defined self-contained in
  ADR-0003 §2 (normative implementation: `tools/plugin-sync`,
  `collide_scan()` / `heal_classify_tier_a()`); this seam references those
  definitions and does not restate them. The hub never spawns shared
  duplicates: install/heal write only to carried surfaces, the flat shared
  layer is foreign territory (`redirect_owner`).
- **R3 — audit/heal for any plugin, all kinds.** `plugin-sync audit` gains a
  read-only collision/shadow detector (SHADOWED / STAMP-DRIFT / DUPLICATE
  with full path / reader_face / managed_by attribution; exit-neutral — a
  surface defect is not sync drift). `plugin-sync heal` keeps the thirteen
  R4 semantics unchanged and widens the Tier-A walk to all carried kinds.

**Verified vendor gaps (ADR-0003 §4).** VG-1 — VS Code APv1 `plugin.schema.json`
1.0.0 has no kinds-declaration fields. VG-2 — the VS Code resolver is
user-over-plugin, so flat `~/.agents/skills` shadow plugin skills (the
"Skills 1" case). VG-4 — zcode `hooks` are supported (manifest key +
`hooks/hooks.json` auto-discovery, included in gate 20); `instructions` has
no declarative form yet — a gap, not a healed kind. These are upstream-asks;
the hub does not work around a vendor resolver by rewriting foreign surfaces.

**Wave status (PR #35, merged `19cd2a9`).** Wave A (ADR-0003 + `validate.py`
gate 20), wave B (audit collision detector) and wave C (heal all-kinds +
stamping) are landed and **L1-accepted** (2026-12-23; merged-state gates
re-verified personally: validate rc=0, gate-20 negatives 20/20, selftest
35/35). The generalization is contracted here and accepted hub-side.

**Live-apply gate.** A live `plugin-sync heal --apply` on a box runs only on
the owner's explicit word at a rotation boundary (R4 precedent; ADR-0003
wave-C gate). Dry-run remains the default; no background or hook-triggered
healing.

## What remains on the vesma side (R4 overlay)

vesma keeps the system-level overlay — "vesma as a whole" — not the general
plugin mechanism:

- **`vesma doctor heal`** (Phase 2, landed): heals stamped `vesma-*`
  duplicates on `artifact_surface` skill faces under a presence-owning
  carrier — dry-run default, mv→verify→auto-rollback, journal, TTL, the same
  core as the thirteen expectations.
- **`integration detect / doctor / prune` over cross-home `known_homes`**
  (M-slice, board card `aa1ce6cb`, PR #559 — in review): the carrier probe
  sweeps the served home, its distrobox siblings, and
  `VESMA_INTEGRATION_EXTRA_HOMES` read-only (uid-guard, cap 16); writes go
  only to an explicit `--home`. The COLLISION class (`surface_collisions`)
  flags a name present on both a proven carrier payload and a stamped
  generic copy; `detect` prints "private wins; generic copy shadows — prune
  candidate", and the doctor Integration section prescribes **prune**
  (mv-only, recoverable) for this class — **never "run update"**. A generic
  copy with no carrier, or an unstamped namesake, is not a collision.
- **Boundary.** vesma prunes only its own stamped legacy flat copies; the
  hub prunes only its own stamped carried artifacts. The vesma overlay does
  not invoke or parse plugin-sync (out of scope below); the hub mechanism
  does not reach into vesma's system integration verdicts.

PR #559 is open (in review, not merged): the COLLISION class, the
`integration prune` verb, and the shadow fail-close are contracted there but
not yet on main. `vesma doctor heal`, the `prune_duplicate_skills` mover, and
the read-only `known_homes` sweep are already landed.

## Cross-leg acceptance (Phase 2 gate, §4)

The Phase 2 gate criteria apply to both legs identically. Each executor —
`vesma doctor heal` and `plugin-sync heal` — is accepted against the same
list:

| Criterion | Meaning for either leg |
|---|---|
| 100% mv | every heal operation is a rename into the leg's backup namespace; nothing is copied and left in place |
| 0 rm | no deletion of live artifacts anywhere in the flow; the only deletion is the TTL purge of the leg's own expired backups (§8 A4) |
| 0 edits to foreign content | unstamped and foreign artifacts pass through untouched; no config-file writes |
| Reappearing duplicate = defect | a healed duplicate must not reappear; recurrence is triaged as a defect against the writer |
| Smoke verifier green or auto-rollback | the composite verifier of §3 must pass after a heal; otherwise the batch auto-rolls back out of the backup |

The same gate binds the generalized hub heal (ADR-0003 wave C): 100% mv /
0 rm / 0 foreign edits, dry-run default, and a live `--apply` only on the
owner's word at a rotation boundary.

The smoke is the composite verifier of §3: stamp and journal inventory,
MCP probes (`initialize` plus a non-empty `tools/list` for our servers),
carrier presence in harness discovery, and the expected-degradation
whitelist (probes of reachability and identity, not functionality).
Results cached by a live process carry the "verify after restart" mark,
not a red verdict.

The §5 security contours bind both legs: TOCTOU discipline, the MCP/config
exclusion, checksum-based freshness for agent-kind artifacts, and the
fail-closed `state_class` default.

## Interface freeze note

The hub leg selects the exact CLI syntax and flag names of
`plugin-sync heal`. This document contracts **semantics** — the numbered
expectations above — not flags. ADR-0003 widens the kind/plugin scope of
these semantics; it does not relax them.

Semantic changes require an Architectural Committee re-review of this seam;
neither leg amends them silently. Examples of semantic changes: relaxing
the MCP/config exclusion, changing the dry-run default, adding background
or hook-based execution, moving internal store files.

The vesma leg consumes nothing from plugin-sync in Phase 2 (see below), so
flag-level drift cannot break it. Semantic drift is guarded by this freeze
note together with the acceptance gate.

## Out of scope

- The vesma leg does not invoke plugin-sync and does not parse its output
  in Phase 2. `redirect_owner` remains a report-and-exact-command verdict;
  auto-execution is a separate decision (§6, open question 3).
- Automatic chaining "vesma redirect → plugin-sync heal" is likewise only
  a separate decision, not part of this seam.
- No shared runtime state: each leg owns its journal, backup namespace, and
  TTL scope; neither leg writes into the other's namespaces.
- The hub's R1–R3 implementation (manifest composition gates, the collision
  detector, the all-kinds heal) lives in agent-plugins, not here; this seam
  contracts expectations only.

## References

- Architectural Committee contract, 2026-12-18, "Integration matrix (HIM) +
  installation self-heal", v1.1 — §3 (healer architecture, composite
  verifier, live-session gate), §4 (phase plan, Phase 2 gate), §5 (accepted
  residual risks, security contours), §6 (open questions), §8 (binding
  amendments A2, A4).
- Hub ADR-0003: `docs/adr/0003-entity-binding-precedence-selfheal.md`
  (`vesmaro/agent-plugins` repository, PR #35 — <https://github.com/vesmaro/agent-plugins/pull/35>).
  §1 composition (R1), §2 precedence doctrine + self-contained
  SHADOWED/STAMP-DRIFT/DUPLICATE definitions (R2), §3 audit/heal
  generalization (R3), §4 vendor gaps VG-1…VG-5. Normative implementation:
  `tools/plugin-sync`, `collide_scan()` / `heal_classify_tier_a()`.
- Hub decision record: `docs/adr/0002-him-matrix-selfheal.md`
  (`vesmaro/agent-plugins` repository).
- Reference implementation: `tools/plugin-sync`, `vesmaro/agent-plugins`
  repository — **current pin:** `v0.6.0` (`7f647f2d` / `main` base `714276b5`,
  blob `39295cc9…381`, sha256 `b6cda7ce…82d8`, refreshed 2027-01-02; prior
  historical pins: contract-time `0d672aea` → 6.23.6 `edd11ff` → 6.24.0
  `19cd2a9` — full anchors in the Companion header above).
- vesma-side executor: `vesma doctor heal`, Phase 2 self-heal, this
  repository (plan line VESMA-R3); M-slice cross-home `known_homes` /
  COLLISION / prune — PR #559 (<https://github.com/vesmaro/vesma/pull/559>),
  board card `aa1ce6cb`.
- vesma precedence canon (owner word 2026-12-23): memory card `dfdf1396`;
  task card `32e58415`; hub-line session card `80092638`; bug-pattern
  `6df91ce3` ("Skills 1" shadowing). Handoff brief
  `agent-plugins-task-entity-binding-precedence-selfheal.md` (vesma
  working-tree handoff, board card `32e58415`).