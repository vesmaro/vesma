# HIM Phase 2 SEAM: `plugin-sync heal` — Interface Expectations from the vesma Leg

**Status:** Seam document — informational for the hub leg (agent-plugins,
self-heal wave R4). No implementation of `plugin-sync heal` lives in this
repository; this file contracts expectations, not code.
**Owner:** vesma leg (this repository) — Phase 2 self-heal, plan line VESMA-R3.
**Consumer:** agent-plugins hub leg — the `plugin-sync heal` executor.
**Contract basis:** Architectural Committee contract of 2026-12-18,
"Integration matrix (HIM) + installation self-heal", v1.1 — accepted,
conditional on the §4 phase gates, owner amendments A1–A4 binding.
All `§n` references below point to that contract.
**Companion:** hub-side decision record `docs/adr/0002-him-matrix-selfheal.md`
in the agent-plugins repository; reference implementation `tools/plugin-sync`
in the same repository (pinned build `0d672aea` at contract time;
re-vendored to hub `edd11ff` / sha256 `82dbb018…c5fb` by the 6.23.6
train — the contract-time build broke on Python 3.14.4 argparse
`SUPPRESS`).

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

```mermaid
flowchart LR
    C["One self-heal contract (§3)<br/>mv to backup, verify, auto-rollback<br/>one acceptance gate (§4)"]
    C --> DH["vesma leg<br/>vesma doctor heal"]
    C --> PH["hub leg, wave R4<br/>plugin-sync heal"]
    DH --> S1["stamped vesma-* duplicates<br/>on artifact_surface skill faces"]
    PH --> S2["stamped duplicates inside<br/>vendor_state carrier stores"]
```

This document states what the vesma leg expects from the hub executor, so
the hub leg can design `plugin-sync heal` in R4 against explicit semantics
instead of guesswork.

## What the vesma leg expects from `plugin-sync heal`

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
`plugin-sync heal` in wave R4. This document contracts **semantics** — the
numbered expectations above — not flags.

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

## References

- Architectural Committee contract, 2026-12-18, "Integration matrix (HIM) +
  installation self-heal", v1.1 — §3 (healer architecture, composite
  verifier, live-session gate), §4 (phase plan, Phase 2 gate), §5 (accepted
  residual risks, security contours), §6 (open questions), §8 (binding
  amendments A2, A4).
- Hub decision record: `docs/adr/0002-him-matrix-selfheal.md`
  (agent-plugins repository).
- Reference implementation: `tools/plugin-sync`, agent-plugins repository,
  pinned build `0d672aea` at contract time (re-vendored to hub `edd11ff` /
  sha256 `82dbb018…c5fb` by the 6.23.6 train).
- vesma-side executor: `vesma doctor heal`, Phase 2 self-heal, this
  repository (plan line VESMA-R3).
