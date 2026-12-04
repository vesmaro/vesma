# zcode-hooks — harness wiring assets (ADR-0053 wave B1/B2, slice B1.1)

Two stdlib-only hook scripts that connect the zcode harness to the vesma
CodeMode plane. This directory is an OPERATOR-facing asset template (the
`contrib/mcp-front` precedent): the scripts ship HERE, the owner copies them
to a stable path and wires the user-config hooks fragment — the runbook
carries the snippet, activation/rollback steps and the channel-verification
procedure.

| File | zcode event | Calls |
|---|---|---|
| `vesma-turn-usage-sender.py` | `Stop` | `POST /signals/turn-usage` — turn-usage money rows + shadow coverage (B2) |
| `vesma-posttooluse-ccr.py` | `PostToolUse` | `POST /hooks/post_tool_call` — CCR compression, returns `additionalContext` (B1) |

Wiring, contracts, auth channel, env knobs, troubleshooting:

**docs/en/admin/runbooks/zcode-codemode-wiring.md** (+ RU mirror in
`docs/ru/admin/runbooks/`).

Hard properties of both scripts (pinned by `tests/test_zcode_hook_assets.py`):

- **fail-open** — any failure exits 0; the agent turn is never blocked;
- **fail-open, но не молчащий** — the core-side typed skips + channel
  reconciliation (n↔m) own the loudness (ADR-0053 §B controls); the sender
  optionally logs content-free failure lines (`VESMA_TURN_USAGE_LOG`);
- **no secrets** — the Bearer token is read per call from the canonical
  ADR-0052 file (0600), never logged, never stored;
- **idempotent** — the sender keeps a per-session tmpfs ledger of sent turn
  ids (server money-plane dedup is real, but the coverage INSERT is not —
  client-side dedup is what keeps `codemode_coverage` dup-free);
- **bounded** — the wrapper enforces its own 10 s deadline and answers an
  empty success on timeout; the sender caps its HTTP budget at 5 s.
