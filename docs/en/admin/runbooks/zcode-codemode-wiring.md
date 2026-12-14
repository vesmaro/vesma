# Runbook: CodeMode harness wiring (zcode)

**🌐 Language / Язык:** English · [Русский](../../../ru/admin/runbooks/zcode-codemode-wiring.md)

Architecture: [ADR-0053](../../../project/adr/0053-codemode-trust-boundary-output-interception.md)
(direction B, wave B1/B2) · Token channel: [ADR-0052](../../../project/adr/0052-seamless-harness-mcp-token-injector.md) ·
Server side: `POST /signals/turn-usage` (`src/vesma/api/main.py`), `POST /hooks/post_tool_call`
(`src/vesma/hooks.py`) · Assets: `contrib/zcode-hooks/`

## What this is

Two stdlib-only hook scripts that connect the zcode harness to the vesma
CodeMode plane. They are REPO ASSETS: this wave ships them in
`contrib/zcode-hooks/`; NOTHING in the prod harness config is changed by the
repo wave — the owner applies the snippet below (and copies the scripts to a
stable path first).

| Script | zcode event | Calls | Effect |
|---|---|---|---|
| `vesma-turn-usage-sender.py` | `Stop` | `POST /signals/turn-usage` | Per-turn usage money rows + shadow coverage (B2 plane: `codemode-shadow-v1` gets fed in prod) |
| `vesma-posttooluse-ccr.py` | `PostToolUse` | `POST /hooks/post_tool_call` | Secret-scan + CCR compression of raw tool output; the marker-headed `compressed_text` returns to the context as `additionalContext` (B1 plane) — but only when the compression meaningfully shortens the output (the B1.5 no-gain guard) |

Both scripts are **fail-open by contract** (ADR-0053 §B controls): any
failure — missing payload, unreadable rollout, dead core, timeout — exits 0
silently (the wrapper prints nothing, which the harness treats as an empty
successful hook answer). The agent turn is never blocked or failed by
telemetry. Skips stay loud SERVER-side: typed skip events + the channel
reconciliation (n↔m) live in the core, not in the hooks.

## The contract (what the scripts rely on)

- **Batch shape** — `TurnUsageSignalIn` (`src/vesma/api/main.py`):
  `harness_id` (`"zcode"`), `session`, optional `project`/`agent`, `turns`
  1..500; each turn: `turn_id` (≤128), `ts` (epoch SECONDS), `model`,
  `status` (`completed`), summed `input`/`cached_read`/`cached_write`/
  `output`, `reasoning=0`, `requests` (the number of model requests in the
  turn). The sender groups the session's rollout requests by `turnId`.
- **Money dedup is server-side** — the unique index
  `(harness_id, session, turn_id)` absorbs replays: the 202 body is
  `{"accepted": N, "deduped": M}`. **Coverage dedup is NOT server-side** —
  `record_codemode_coverage` is a plain INSERT, so a replayed signal would
  duplicate coverage rows. The sender therefore keeps a per-session LEDGER
  of already-sent turn ids (tmpfs: `$XDG_RUNTIME_DIR/vesma-turn-usage/`,
  fallback `/dev/shm/`) and only POSTs turns missing from it. Ledger loss is
  survivable (the money plane dedups); its only cost is one coverage dup.
- **CCR envelope** — the wrapper takes `compressed_text` from the hook
  response and prints one HookJSONOutput:
  `{"hookSpecificOutput": {"hookEventName": "PostToolUse",
  "additionalContext": <compressed_text>}}`. The B0 spike verdict: hook
  output is APPEND-ONLY (native output substitution is a later B1 design
  item); >10K symbols are moved to the artifact store by the harness itself.
- **Deadline** — the wrapper enforces its own 10 s deadline (overridable);
  a timeout returns an EMPTY successful answer, never a stalled turn.

## The B1.5 no-gain guard

A compression that does not EARN its context lane is suppressed instead of
appending a near-verbatim duplicate: the append-only `additionalContext`
lane makes the model window pay TWICE (raw output + copy) — a branch
measured token-negative on real tool outputs (≈0% reduction on MCP JSON /
file reads / bash output). Two server legs, both the typed
`skip_reason: 'no_gain'`:
`hooks.min_output_chars` (default 2,048 chars — below the floor the
compression is not even attempted) and `hooks.min_reduction_pct` (default
10.0% — the compress ran and its cache row landed, but a below-threshold
`compressed_text` is withheld).

The wrapper adds the client-side defense-in-depth: it re-checks the SAME
two conditions from the bytes it itself sent —
`VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS` (default 2,048, aligned with the
server floor) and `VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO` (default 0.8:
the envelope prints only when the compressed body is at most 80% of the raw
length, i.e. ≥20% shorter) — and prints nothing otherwise. A suppressed
envelope is counted LOCALLY in the window's reasons map under `no_gain`
(the attempt still counts in n; nothing transport-shaped failed). Both env
knobs are floors, not switches: a non-positive value falls back to the
default — the guard cannot be disabled from the environment.

**Version skew — update the pair.** The wrapper's local skips ride the
`POST /signals/tool-calls` reasons map, whose slug domain is CLOSED on the
core side; `no_gain` exists there only since B1.5. A NEW wrapper against an
OLD core gets its signal chunks refused 422 (fail-closed — the whole row,
not just the unknown slug), so the window never closes: update the wrapper
and the core AS A PAIR.

## Auth channel

- Default local deployment (`api.auth_enabled=false`, loopback bind): the
  REST endpoints need no credentials; the `Authorization` header, if sent,
  is ignored.
- Both scripts attach `Authorization: Bearer <token>` read from the
  canonical ADR-0052 agent-token file (`~/.secrets/vesma_zcode_agent_token`,
  0600) when that file exists. The token is never logged, never echoed, and
  never stored by the scripts.
- Honest note: the agent token is the `/mcp` plane credential. If
  `api.auth_enabled=true` (multi-principal), the REST plane admits `mnk_`
  API tokens (ADR-0014 direct-bearer path) — under that posture point
  `VESMA_AGENT_TOKEN_FILE` at an `mnk_` token file for these hooks.

## Activate

```sh
# 0. Core up: vesma serve (REST 127.0.0.1:8787), vitals.enabled=true,
#    codemode.enabled=true (prod default — the shadow gate).
# 1. Copy the assets OUT of the repo checkout to a stable path
#    (repo worktrees move on every update; do not wire checkout paths):
install -m 755 contrib/zcode-hooks/vesma-turn-usage-sender.py \
  contrib/zcode-hooks/vesma-posttooluse-ccr.py ~/.local/share/vesma/zcode-hooks/
# 2. Merge the hooks fragment into ~/.zcode/cli/config.json (below).
# 3. START A NEW zcode SESSION — the config is read at session start;
#    a live session does not pick the hooks up (hot-reload does not
#    apply to the hooks key).
```

The fragment (merge into the existing `hooks` key; `events.PostToolUse` is a
LIST — add this entry alongside any existing ones, do not replace them):

```json
{
  "hooks": {
    "enabled": true,
    "events": {
      "Stop": [
        {
          "hooks": [
            {
              "type": "command",
              "command": "/home/USER/.local/share/vesma/zcode-hooks/vesma-turn-usage-sender.py",
              "timeout": 15
            }
          ]
        }
      ],
      "PostToolUse": [
        {
          "matcher": "*",
          "hooks": [
            {
              "type": "command",
              "command": "/home/USER/.local/share/vesma/zcode-hooks/vesma-posttooluse-ccr.py",
              "timeout": 12
            }
          ]
        }
      ]
    }
  }
}
```

Substitute the real home path in both `command` values. `timeout` is the
harness-side runner budget — keep it ABOVE each script's internal deadline
(10 s for the wrapper; 5 s HTTP for the sender) so the script's own
fail-open answer always wins the race.

## The compaction probe (card 657b3bd0 PoC — operator opt-in)

`vesma-sessionstart-compact.py` is the compaction bridge's evidence
step: the zcode hook surface has NO compaction event, but SessionStart
hooks DO run with `source="compact"` after a compaction. The probe
appends ONE JSONL row per firing to
`$XDG_RUNTIME_DIR/vesma-compaction/probe.jsonl`
(`VESMA_COMPACTION_PROBE_LEDGER_DIR` overrides): the payload's key
NAMES, safe ids (source/session/cwd), and the transcript file's
existence/size/mtime — never payload values, never content, nothing is
sent anywhere. After one real compaction the ledger answers whether the
in-repo bridge is possible (the recovered window is POSTed to
`POST /context/rewrite`, the ADR-0018 REST twin) or a harness-side
PreCompact hook is required (cross-project — the owner's call).

Activate (opt-in, same manual-fragment precedent):

```json
"SessionStart": [{ "matcher": "compact", "hooks": [{ "type": "command",
  "command": "python3 -I <stable-path>/vesma-sessionstart-compact.py", "timeout": 5 }] }]
```

Verify: after a real compaction the ledger carries a row with
`"event": "sessionstart-compact"`; the transcript object tells whether
the pre-compaction content is reachable. Fail-open: the script exits 0
on every error path and never blocks a session start.

## Verify the channel

```sh
# 1. Core alive (no auth needed on the default loopback bind):
curl -s http://127.0.0.1:8787/health
# 2. After one live turn in a WIRED session — money rows landed:
#    turn_usage rows with harness_id='zcode' (sidecar metrics.sqlite),
#    and codemode_coverage rows for the same turn_ids (the B2 plane fed).
# 3. The wrapper: context shows the [compressed: hash, N→M] marker text
#    after big tool outputs; the CCR store holds the originals.
# 4. Sender skips are visible (opt-in): set VESMA_TURN_USAGE_LOG to a
#    writable path — failures append content-free one-liners there.
# 5. Channel reconciliation (B1.3): after ≥20 wrapper calls or ≥600 s in
#    a session, a codemode_channel signal row lands (sidecar); the core
#    manager job (every codemode.channel_reconcile_interval_sec, 900 s
#    default) writes a verdict row — check the newest kind='reconcile'
#    row: verdict 'ok' means n≈m; 'drift' means the client counted more
#    channel entries than the core processed (a WARNING is in the core
#    log; the kill switch is MANUAL — hooks are never stopped).
```

## Roll back

1. Remove the `Stop` and `PostToolUse` entries from the hooks fragment
   (keep any pre-existing entries) and start a new session.
2. Nothing else persists: the ledger is runtime tmpfs state and can be
   deleted or just left to vanish on reboot; the scripts hold no other
   state.

## Env knobs (both scripts)

| Variable | Default | Meaning |
|---|---|---|
| `VESMA_API_URL` | `http://127.0.0.1:8787` | Core REST base |
| `VESMA_AGENT_TOKEN_FILE` | `~/.secrets/vesma_zcode_agent_token` | Bearer source (ADR-0052 pattern) |
| `VESMA_ZCODE_ROLLOUT_DIR` | `~/.zcode/cli/rollout` | model-I/O JSONL root (sender) |
| `VESMA_TURN_USAGE_LEDGER_DIR` | `$XDG_RUNTIME_DIR/vesma-turn-usage`, fallback `/dev/shm/...` | sender dedup ledger |
| `VESMA_TURN_USAGE_LOG` | unset = no log file | failure-only, content-free lines (capped at 200) |
| `VESMA_TURN_USAGE_HTTP_TIMEOUT_S` | `5` | sender HTTP timeout |
| `VESMA_POSTTOOLUSE_TIMEOUT_S` | `10` | wrapper whole-hook deadline |
| `VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS` | `2048` | no-gain guard floor (B1.5): raw outputs smaller than this never get an envelope; aligned with the server's `hooks.min_output_chars`; non-positive → default (cannot disable) |
| `VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO` | `0.8` | no-gain guard ratio (B1.5): the envelope prints only when the compressed body is ≤ this fraction of the raw length (≥20% shorter); non-positive → default (cannot disable — defense-in-depth) |
| `VESMA_CODEMODE_CHANNEL_LEDGER_DIR` | same dir as the sender ledger (`$XDG_RUNTIME_DIR/vesma-turn-usage`, fallback `/dev/shm/...`) | wrapper n-counters ledger (B1.3), file `channel-<session>.json` |
| `VESMA_CODEMODE_SIGNAL_EVERY_CALLS` | `20` | send the counter chunk after N wrapper calls |
| `VESMA_CODEMODE_SIGNAL_EVERY_SEC` | `600` | ...or when the window is this old (seconds) |
| `VESMA_CODEMODE_CHANNEL_LOG` | unset = no log file | wrapper channel-signal failures, content-free (capped at 200) |

## Troubleshooting

- **No coverage rows after a live turn** — check the shadow gate
  (`codemode.enabled`, prod default on) and the metrics plane
  (`vitals.enabled`; a disabled plane answers 503 to the sender, which
  fail-opens silently), then the sender's ledger: a turn id already in the
  ledger is never re-POSTed (delete the ledger file to force a replay — the
  money plane dedups, the coverage INSERT duplicates, so do it knowingly).
- **422 (the window counts `http_4xx`)** — with a current core this is NOT
  the over-cap path: per ADR-0053 over-cap skips compression, NOT the scan
  (server-side `skip_reason: over_cap`, no error). A 422 on
  `POST /signals/tool-calls` most often means the B1.5 pairing is violated —
  a new wrapper reporting `no_gain` against an old core whose closed slug
  domain predates it; update wrapper and core AS A PAIR (see the no-gain
  guard section).
- **429** — the per-harness rate cap (120 signals/min) fired; a healthy
  Stop cadence is orders of magnitude below it.
- **Hooks never fire** — the hooks key is read at session start: start a
  NEW session; verify the fragment merged into `hooks.events` (entries are
  lists; a duplicate replace of an existing entry loses the neighbor hook).
- **Subagent sessions** — Stop events for subagent session ids are handled
  the same way (their rollouts exist per session); a missing rollout file
  is a silent no-op.
