# Logging — structure, levels, and the consolidated view

How vesma records, masks, retains, and surfaces its logs (ADR-0054). The
architecture builds on the existing anchors — the logsink §3.4 grammar,
`SYSLOG_IDENTIFIER=vesma-*` in journald, and the single secrets detector
(`vesma.secrets_detector`) — with no new daemon and no second system.

## The record format

```
<ts UTC RFC3339> <LEVEL> <namespace> <message>[ k=v…]  [req=<id>]
```

- The namespace (`vesma.<surface>.<component>`) is the record's
  identity — no separate surface tag is emitted.
- `req=<id>`: a content-independent, randomly-generated correlation id
  born at the boundary (CLI invocation, HTTP request, IPC). It exists to
  correlate log and metric views during incident analysis; request ids
  are never used as metric labels (cardinality guard, ADR-0026).

## Component levels

`logging.components` — per-component levels with fail-fast validation:

```yaml
logging:
  level: INFO
  components:
    vesma.api: INFO
    vesma.codemode: WARNING   # security floor: WARNING..ERROR only
    uvicorn.access: WARNING   # third-party default; user keys win
```

- An invalid LEVEL string fails fast (config defect = loud refusal).
- `vesma.codemode` and `vesma.audit` clamp to **[WARNING, ERROR]** —
  their ERROR audit records (the M5 class, ADR-0053) can never be
  silenced by config; you may reduce verbosity to ERROR, never to
  CRITICAL.
- Third-party defaults: `uvicorn.access=WARNING`, `httpx=WARNING`,
  `urllib3=WARNING`, `uvicorn.error=INFO`; an operator key wins.
- Unknown third-party names warn (may be a legitimate library).

## Never log (level-independent rules)

Never place in any log record, at any level (the masking choke masks
accidental leaks, but composition rules come first):

- memory content (recall output is DATA — a log copy lives outside the
  TTL/forget semantics),
- raw tokens, keys, passwords (use `event=` codes, not values),
- environment dumps, `/proc/*/cmdline`,
- full paths with the username (normalize `~`).

The masking choke is level-independent: a DEBUG record with a token
comes out masked — pinned by test (ADR-0054 nodes 3/5).

## Masking

Every sink sits behind ONE choke — `vesma.log_masking.mask_log_text`:

- **Tier 1 (fast path):** credential-shaped `key=value` fields
  (`token=`, `api_key=`, `authorization=`, …) are masked by key alone.
- **Tier 2:** the single detector (`secrets_detector`) covers free text;
  canonical id shapes (uuid4, hex trace-ids) sit below its entropy
  threshold and are never painted (FP=0 on canonical shapes — pinned).
  FP tuning happens inside the detector — never a second scanner.
- **Dual fail:** a detector import failure refuses the sink's start;
  a runtime failure emits `<log-record-mask-error>` (a raw record is
  never written) and bumps the born-final error counter.

Covered sinks: root-chain console + file (MaskingFormatter), the
supervisor child forward (`emit_child_forward`), the logsink emitters
(journald and file-mode), `HistoryJournal.append`, and the consolidated
viewer (historic unmasked content cannot leak through the viewer).

## Retention

Rotated log files are swept by age in the service cycle:

- default **14 days**, hard ceiling **90 days** (= the metrics TTL —
  one family of numbers at the ceiling);
- the sweep runs at service start + every 24h (daemon thread); the CLI
  never deletes;
- only rotated files (`vesma.log.N`) of the active log directory;
  the live file is never swept;
- failures are logged as WARNINGs (fail-loud, non-fatal);
- files keep 0600; tmpfs hook ledgers are ephemeral by nature and
  outside the sweep.

## The consolidated view

`vesma service logs` — the one operator command (ADR-0054 node 1):

```
vesma service logs                       # merged view (default --source=all)
vesma service logs --source=core         # the vesma.log file leg
vesma service logs --source=journal      # journald SYSLOG_IDENTIFIER=vesma*
vesma service logs --source=hooks        # hooks tmpfs ledgers
vesma service logs NAME                  # component ring buffer (as before)
vesma service logs --since 2026-12-11 --tail 200
```

Empty output names the sources checked — silence is never an answer.
`vesma logs` remains the pipeline-trace viewer (topology v2).
`--follow` polls new lines (1s) until Ctrl+C.

## Hooks contract (out-of-process surfaces)

The stdlib-only hook scripts are **emit-only citizens**: they write the
same line format into their tmpfs ledgers, never read config or loggers;
durability goes only through `POST /signals` into the service log; the
ledger paths live in `logging.hooks_ledgers` (the viewer reads the
registry, not hardcoded paths). Content-free failure lines (exception
name only) are a NORM of the contract, not a practice.
