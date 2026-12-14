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
| `vesma-posttooluse-ccr.py` | `PostToolUse` | `POST /hooks/post_tool_call` — CCR compression, returns `additionalContext` (B1); plus `POST /signals/tool-calls` — the n-side counter chunk of the channel reconciliation (B1.3) |
| `vesma-sessionstart-compact.py` | `SessionStart` (source `compact`) | tmpfs-ledger PROBE only (card 657b3bd0 PoC, operator opt-in) — records what the harness hands a compact hook and whether the pre-compaction transcript is reachable; NO content is sent. The bridge body (`POST /context/rewrite` with the recovered window) activates by evidence. |

**Channel reconciliation (B1.3, ADR-0053 §Контролы B п.3).** The wrapper
counts its OWN channel attempts per session (n) and the transport failures
among them (POST failed / timed out / non-2xx — the client-side
`transport_error`), in a tmpfs ledger next to the sender's
(`channel-<session>.json` in `$XDG_RUNTIME_DIR/vesma-turn-usage/`,
fallback `/dev/shm`; `VESMA_CODEMODE_CHANNEL_LEDGER_DIR` overrides). When
the window reaches 20 calls or ages past 600 s (both env-overridable), the
wrapper POSTs one `POST /signals/tool-calls` counter chunk — bounded by
the same 10 s deadline, sent AFTER the envelope is out, failed sends keep
the window pending (the next trigger re-sends it). The core's manager job
(`codemode.channel_reconcile_interval_sec`, 900 s default) reconciles the
client n against the server-processed m rows and writes a
`codemode_channel` verdict row; `drift > max(3, 5% of n)` → a `drift`
verdict + a WARNING in the core log. The kill switch stays MANUAL — the
job never stops the hooks.

**Compaction probe (card 657b3bd0 PoC, wave N4 — operator opt-in).**
`vesma-sessionstart-compact.py` answers one question with evidence: what
does the zcode harness hand a SessionStart hook when `source="compact"`,
and is the pre-compaction transcript still reachable on disk afterwards?
Each firing appends ONE JSONL row (payload key NAMES, safe ids, the
transcript file's existence/size/mtime — never payload VALUES, never
content) to `$XDG_RUNTIME_DIR/vesma-compaction/probe.jsonl`
(`VESMA_COMPACTION_PROBE_LEDGER_DIR` overrides). Nothing is sent
anywhere; the engine's `POST /context/rewrite` twin is the bridge's
future sink, activated only after one real compaction proves the data
is recoverable (else the fix is a harness-side PreCompact hook —
cross-project, the owner's call). Wiring: a manual `SessionStart`
entry in the user-config `hooks.events` (matcher `compact`, `python3
-I`, timeout 5) — same manual-fragment precedent as the other two
scripts; card 320a5e69 tracks moving the whole family into the plugin.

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
- **emit-only citizens of the log architecture** (ADR-0054, Q7): the
  scripts write the same line format into their tmpfs ledgers, never read
  config or loggers; durability goes ONLY through `POST /signals` into the
  service log (tmpfs is ephemeral by nature); the ledger paths live in
  `logging.hooks_ledgers` (the consolidated viewer reads the registry, not
  hardcoded paths); content-free failure lines (exception name only, no
  URL/endpoint/response) are a NORM of the contract; ledger content never
  enters prompts or URLs; a ledger is untrusted-append, not a security
  boundary;
- **idempotent** — the sender keeps a per-session tmpfs ledger of sent turn
  ids (server money-plane dedup is real, but the coverage INSERT is not —
  client-side dedup is what keeps `codemode_coverage` dup-free);
- **bounded** — the wrapper enforces its own 10 s deadline (the channel
  signal rides the same budget, never outlives it) and answers an
  empty success on timeout; the sender caps its HTTP budget at 5 s.
