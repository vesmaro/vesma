# CLI Reference

**🌐 Language / Язык:** English · [Русский](../../ru/user/cli-reference.md)

> Complete reference for the `vesma` command-line tool.

The CLI is a thin Typer-based wrapper around [`MemoryManager`](../architecture/overview.md#memorymanager). It uses Rich for table / colour output and is the most convenient way to interact with Vesma from a shell.

The full set of subcommands is defined in `src/vesma/cli/main.py`. This page mirrors what the source actually exposes — every example here is runnable on a clean install.

For a step-by-step first run, see [getting-started.md](getting-started.md). For programmatic access, see [mcp-tools.md](mcp-tools.md) and [http-api.md](http-api.md).

---

## Synopsis

```text
vesma [GLOBAL-OPTIONS] SUBCOMMAND [SUBCOMMAND-OPTIONS] [ARGS]
# options go AFTER the subcommand word (before it they are ignored)
```

| Subcommand | Purpose |
|------------|---------|
| [`add`](#add) | Create a new memory entry |
| [`ingest`](#ingest) | Ingest external content: `ingest url URL` / `ingest file PATH` |
| [`search`](#search) | Hybrid FTS5 + vector search |
| [`recall`](#recall) | List recent memories; `recall agent` scopes to one agent |
| [`tags validate`](#tags-validate) | Validate the tag contract across the live store; exit 1 on violations |
| [`tags audit`](#tags-audit) | Scan for tag-contract non-conformance; `--apply` heals additively |
| [`workflow`](#workflow) | Memory workflow lifecycle: `get` / `set` / `history` |
| [`delete`](#delete) | Soft-delete a memory (tombstone; no undelete in Stage 1) |
| [`reown`](#reown) | Operator-only ownership reassignment (`--agent` + mandatory `--reason`, audit log) |
| [`stats`](#stats) | Show health counters |
| [`fts`](#fts) | FTS5 index management (`rebuild`) |
| [`processor`](#processor) | Background pipeline control: `status` / `run` / `start` / `stop` |
| [`reindex`](#reindex) | Re-embed all published memories into the vector index |
| [`filter`](#filter) | Run the Context Filter on a memory |
| [`backfill-embedding-ids`](#backfill-embedding-ids) | Stamp `memories.embedding_id` from the vector store (search v2); dry run by default |
| [`edge-stats`](#edge-stats) | edge_stats feedback-table maintenance: `stats` / `purge` |
| [`serve`](#serve) | Start the HTTP API server (FastAPI / Uvicorn) |
| [`mcp-server`](#mcp-server) | Start the MCP stdio server for VS Code Copilot |
| [`mcp-bridge`](#mcp-bridge) | Run the stdio<->HTTP MCP bridge (the plugin connector front) |
| [`migrate from-ai-brain`](#migrate-from-ai-brain) | One-shot import from a legacy `ai-brain` install |
| [`auth`](#auth) | API bearer tokens (`auth token`) and TOTP 2FA (`auth totp`) |
| [`agent-token`](#agent-token) | W3 AgentGateway tokens: `issue` / `rotate` / `revoke` / `list` |
| [`integration`](#integration) | Deploy / verify the integration layer (`setup` / `update` / `verify` / `detect` / `uninstall`; full guide: [integration-guide.md](integration-guide.md)) |
| [`completion`](#completion) | Install shell completion (bash / zsh / fish) |
| [`doctor`](#doctor) | Diagnose the installation (`fix` / `paths` / `service` / `heal` subcommands; checks: config, database, vault, …) |
| [`service`](#service) | Vesma service (USER profile): `install` / `uninstall` + supervisor control (`status` / `health` / `start` / `stop` / `restart` / `logs` / `run`); lifecycle verbs take NAME or `--all` in topological order |
| [`service components`](#component-commands) | Component registry: `install` / `update` / `configs` / `status` — the canonical home of the former top-level component verbs |
| [`system`](#system) | SYSTEM profile (FHS, root): `install` / `update` / `uninstall` — plus `doctor` and `config` (`set --file` is the only conffile write) |
| [`config`](#config) | Inspect / validate the USER profile's config — read-only (`show` / `validate` / `paths`) |
| [`self-update`](#self-update) | Application self-update family (`check` / `apply` / `timer` / `components`) — the canonical name of the former top-level `update` |
| [`export`](#export) | Export memories to a JSON / SQLite backup (details: [export-import.md](export-import.md)) |
| [`import`](#import) | Import memories from an export file (details: [export-import.md](export-import.md)) |
| [`logs`](#logs) | View pipeline traces (`--task`, `--project`, `--follow`); `logs NAME` answers the old component habit with a redirect to `service logs` |
| [`integration memory`](#integration-memory) | Memory-attachment status per harness — the canonical home of the former `memory status` |
| [`sync`](#sync) | Federation batch sync export / import (details: [sync.md](sync.md)) |
| [`meta-poll`](#meta-poll) | Federation metadata poll: run one poller pass manually (S2 phase 2) |
| [`fetch`](#fetch) | S2 lazy fetch: pull full records from an origin peer (explicit, confirmed) |
| [`scanner`](#scanner) | Background secrets scanner: `run` / `status` |
| [`graph`](#graph) | Project-graph registration lifecycle: `register` / `repoint` / `delete` + graph service-user grants (`grant` / `revoke` / `grants list`) |
| [`metrics`](#metrics) | Money metrics over the turn-usage plane: `baseline` / `session-type` |
| [`ledger`](#ledger) | Session Context Ledger operator surface: `status` / `verify` / `purge` / `close` / `disable` / `enable` |
| [`awareness`](#awareness) | Native awareness heartbeat: `get` / `set` (mode switch) / `stats` (gate metrics) |

> The `tags` group also provides `tags normalize` and `tags rename` (bulk prefix rename with dry-run); `migrate tags` is a deprecated alias for `vesma tags rename --from gcw: --to vesma: --no-dry-run`. Renames of the project namespace do not touch the subtype prefix. `vesma:` is the canonical storage prefix (6.0 flip); the legacy `mnemos:` spelling is accepted as an input alias everywhere (see [tag-contract.md](tag-contract.md)).

### Hidden deprecated aliases (CLI topology v2)

The pre-topology-v2 spellings still run — identical behavior plus a one-line `[deprecated]` hint on stderr, hidden from `--help`; removal not before 9.0. The canonical home of each (documented in its section below):

| Hidden deprecated spelling | Canonical |
|----------------------------|-----------|
| `vesma install [NAME\|--all]` | `vesma service components install` |
| `vesma update [NAME\|--all]` | `vesma service components update` (the app self-update flag forms live on `vesma self-update`) |
| `vesma status [NAME]` | `vesma service components status` |
| `vesma configs [NAME]` | `vesma service components configs` |
| `vesma start\|stop\|restart NAME\|--all` | `vesma service start\|stop\|restart` |
| `vesma task-logs` | `vesma logs` |
| `vesma memory status` | `vesma integration memory` |
| `vesma service install\|uninstall\|update --system` | `vesma system install\|uninstall\|update` |

`vesma logs NAME` (the old component-logs habit) is not an error and not an alias swap: the trace view still prints, plus a loud stderr redirect naming `vesma service logs NAME` — the canonical component-logs home.

---

## Global options

Most subcommands accept a `--config / -c` flag pointing at a YAML file. Search order is:

1. `--config` argument (if present)
2. `$VESMA_CONFIG` env var (canonical since 5.3; the 5.0–5.2 spelling `VESMA_CONFIG` and the 4.x spelling `VESMA_CONFIG` are no longer read as of 6.0.0)
3. `./config.yaml` in the current working directory
4. `~/.vesma/config.yaml`

```bash
vesma --help
vesma add --help
```

The only other global flags are `--version / -V` (print the version) and `--verbose / -v` (DEBUG logging for `vesma serve` and `vesma mcp-server`). To change the log level permanently, set `logging.level` in the config file or the corresponding env var:

```bash
VESMA_LOGGING__LEVEL=DEBUG vesma serve      # the only honoured spelling (6.0.0 retired the 5.0–5.2 VESMARO_* and 4.x VESMA_* spellings)
```

---

## Environment variables

All settings are env-overridable via the `VESMA_` prefix (canonical since 5.3). Nested keys use `__` as the delimiter.

| Variable (canonical) | Default | Purpose |
|----------|---------|---------|
| `VESMA_CONFIG` | — | Path to `config.yaml` |
| `VESMA_VESMA__DATA_DIR` | `~/.vesma/data` | SQLite DB + vector index (canonical form) |
| `VESMA_VESMA__VAULT_PATH` | `~/.vesma/vault` | Obsidian mirror directory (canonical form) |
| `VESMA_VESMA__STRICT_TAG_CONTRACT` | `true` | Enforce M2 tag schema |
| `VESMA_API__HOST` | `127.0.0.1` | Default for `vesma serve` |
| `VESMA_API__PORT` | `8787` | Default for `vesma serve` |
| `VESMA_SEARCH__HYBRID_ALPHA` | `0.5` | Vector weight in RRF fusion |
| `VESMA_EMBEDDING__PROVIDER` | `nano` | `nano` (vesma-embed-v1, bundled) / `onnx` / `ollama` / `sentence-transformers` |
| `VESMA_LLM__PROVIDER` | `ollama` | LLM for synthesis + context filter |
| `VESMA_LLM__MODEL` | `qwen2.5:3b` | LLM model name |
| `VESMA_AUTO_COLLECT` | `0` | Set `1` to enable MCP auto-collect mode |
| `VESMA_LOGGING__LEVEL` | `INFO` | Python logging level |

> **Retired spellings: `VESMARO_*` (5.0–5.2) and `VESMA_*` (4.x).** The table above lists the canonical `VESMA_*` names — the only ones read as of 6.0.0 (the ADR-0031 dual-read period is over; exports of only a deprecated spelling fall through to defaults). The short forms `VESMA_DATA_DIR` / `VESMA_VAULT__VAULT_PATH` are #139 compatibility aliases for the nested canonical names — a nested canonical name wins on conflict.

> **Legacy aliases.** The short forms predate the nested naming and are kept for compatibility (#139). Both forms work. On conflict the canonical env name — and an explicit value in the config file — wins over the legacy alias; the alias only fills the gap that would otherwise fall through to the default.

---

## `add`

Create a new memory entry (quick-capture). File and URL ingest are subcommands now — see [`ingest`](#ingest) (CLI-architecture rework W3: a subcommand names the function, a flag only configures it).

```text
vesma add [CONTENT] [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `CONTENT` (positional) | — | Text to remember. If omitted, reads from stdin. |
| `--title / -t` | auto | Short title. Auto-generated from content if omitted. |
| `--tags / -T` | `""` | Comma-separated tags (e.g. `project:test,agent:me,vesma:learning`). |
| `--file / -f` | — | Import the contents of a file. Mutually exclusive with `CONTENT` and `--url`. |
| `--url / -u` | — | Fetch and ingest a URL. Requires tags. |
| `--source / -s` | `cli` | Memory source enum: `manual`, `web`, `file`, `mcp`, `obsidian`, `cli`, `rule`, `synthesized`. |
| `--type` | `note` | Memory type: `note`, `fact`, `snippet`, `bookmark`, `conversation`, `session_context`. |
| `--dry-run` | `false` | Validate tags and preview context-filter stats without saving. With `--file` (deprecated), previews the file's text. |
| `--config / -c` | — | Path to `config.yaml`. |

> **Deprecated flag forms: `--file / -f`, `--url / -u`.** The old flag forms still work as hidden deprecated aliases — identical behavior, plus a one-line `[deprecated]` hint on stderr. Use `vesma ingest file PATH` / `vesma ingest url URL` instead; the flags are not removed before 6.0.

> **Tag contract.** Every entry must have `project:<slug>`, `agent:<slug>`, and at least one `vesma:<subtype>`. The CLI enforces this in strict mode (the default). See [tag-contract.md](tag-contract.md) for the full schema.

### Examples

```bash
# Inline content
vesma add "Use uv, not pip" --tags "project:vesma,agent:tech-writer,vesma:learning"

# With a title
vesma add "Always validate SQL with parameterized queries" \
  --title "SQL safety rule" \
  --tags "project:vesma,agent:security,vesma:rule,severity:high"

# From a file
vesma add --file ~/notes/architecture.md --tags "project:vesma,agent:tech-lead,vesma:decision"

# From a URL (fetches, extracts, saves)
vesma add --url https://example.com/article --tags "project:research,agent:user,vesma:learning"

# From stdin
echo "Pinned CVE-2026-45829 in chromadb 1.5.9" \
  | vesma add --tags "project:vesma,agent:sre,vesma:bug-pattern,severity:medium"
```

---

## `ingest`

Ingest external content into the memory store: a web page or a local file's text. These subcommands carry the former `add --url` / `add --file` behavior (CLI-architecture rework W3).

### `ingest url`

Fetch a web page, extract the main text, and save it as a memory.

```text
vesma ingest url URL [OPTIONS]
```

| Argument / Option | Default | Description |
|-------------------|---------|-------------|
| `URL` (positional) | — | URL to fetch, extract, and save. |
| `--tags / -T` | `""` | Comma-separated tags. Required (tag contract). |
| `--config / -c` | — | Path to `config.yaml`. |

### `ingest file`

Save a local file's text content as a memory.

```text
vesma ingest file PATH [OPTIONS]
```

| Argument / Option | Default | Description |
|-------------------|---------|-------------|
| `PATH` (positional) | — | File whose text content is saved. |
| `--title / -t` | auto | Short title. Auto-generated from content if omitted. |
| `--tags / -T` | `""` | Comma-separated tags. |
| `--source / -s` | `cli` | Memory source enum (same values as `add`). |
| `--dry-run` | `false` | Validate tags and preview context-filter stats without saving. |
| `--config / -c` | — | Path to `config.yaml`. |

### Examples

```bash
# From a URL (fetches, extracts, saves)
vesma ingest url https://example.com/article --tags "project:research,agent:user,vesma:learning"

# From a file
vesma ingest file ~/notes/architecture.md --tags "project:vesma,agent:tech-lead,vesma:decision"

# Preview the filter stats for a file without saving
vesma ingest file ~/notes/architecture.md --dry-run --tags "project:vesma,agent:tech-lead,vesma:decision"
```

---

## `search`

Hybrid search: FTS5 + vector + Reciprocal Rank Fusion.

```text
vesma search QUERY [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `QUERY` (positional) | — | Natural-language search string. |
| `--limit / -l` | `10` | Maximum results. |
| `--project / -p` | — | Restrict to a single project slug. |
| `--tags / -T` | — | Comma-separated tags to filter by. |
| `--include-raw / --published-only` | `--include-raw` | Include `raw`/`processing` entries (default), or restrict to `published` knowledge. |
| `--status` | — | Filter by status (`raw`/`processing`/`processed`/`published`/`archived`); takes precedence over `--include-raw`. |
| `--threshold` | config / built-in floor | Minimum semantic (vector-leg cosine) relevance for a result with no lexical match. `0` disables the gate for this call. |
| `--config / -c` | — | Path to `config.yaml`. |

The score is the fused RRF score, with 0.0 = no match and 1.0 = top hit. By default raw entries are searched too — a just-added memory stays `raw` until the knowledge pipeline publishes it; use `--published-only` to restrict results to the vector-index scope.

**Relevance gate.** The CLI drops results that carry no lexical (FTS) match and whose raw semantic similarity is below the floor — a garbage query says "no relevant results" instead of returning the whole store. The floor resolves per call (`--threshold`), then from `search.min_relevance` in the config (a pure threshold; `0` = unset), then a built-in `0.70` calibrated against the bundled nano embedder. Machine-wide OFF is the explicit `search.cli_relevance_gate: false` config key; when the gate hides some — but not all — results, the CLI says how many were hidden.

### Examples

```bash
# Plain search
vesma search "embedding model"

# With project filter
vesma search "CVE" --project vesma --limit 20

# Wide-net recall
vesma search "decision" --limit 50
```

For richer query power over HTTP, use the API `POST /search` (see [http-api.md#search](http-api.md#search)).

---

## `recall`

List recent memories, optionally scoped to a project. Per-agent recall is the `recall agent` subcommand (CLI-architecture rework W2: a subcommand names the function, a flag only configures it).

```text
vesma recall [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--project / -p` | — | Project slug to filter on. |
| `--limit / -l` | `10` | Maximum results. |
| `--config / -c` | — | Path to `config.yaml`. |

When `--agent` is passed **without** a query, the result is the N most recent entries for that agent, ordered by `created_at desc`. This is the same data the MCP tool [`vesma_agent_recall`](mcp-tools.md#vesma_agent_recall) returns.

### Examples

```bash
# Most recent 10 entries for any agent
vesma recall

# Per-agent recall (M3)
vesma recall agent tech-writer

# Query-scoped per-agent recall
vesma recall agent sre "deploy checklist"

# Combined
vesma recall agent sre --project vesma --limit 25
```

---

## `tags validate`

Validate the tag contract across the LIVE store (the SQLite store from `--config`). Every entry needs at least one `project:*`, one `agent:*` and one subtype tag (`vesma:*`; legacy `mnemos:*` counts) — the same contract the doctor's tag-contract check and `vesma tags audit` enforce. Each non-conformant entry is reported with its id, current tags and the missing prefixes.

```text
vesma tags validate [VAULT_PATH] [--config PATH]
```

| Argument / Option | Description |
|----------|-------------|
| `VAULT_PATH` (positional) | Deprecated — accepted for backward compatibility, not used; the scan always covers the live store. |
| `--config / -c` | Path to `config.yaml`. |

Exit code is `1` when violations exist and `0` on a clean store (CI-friendly). Pair with `vesma tags audit --apply` for the bulk heal.

### Example

```bash
# CI gate: non-zero exit on a violating store
vesma tags validate
```

---

## `tags audit`

Scan the SQLite store for tag-contract non-conformance and optionally heal. Every entry needs at least one `project:*`, one `agent:*` and one `vesma:*` tag (the same contract the doctor's "Tag contract" check enforces); entries whose tags JSON is unparseable are flagged too.

```text
vesma tags audit [--apply] [--limit N] [--json]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--apply` | `false` | Heal: add the missing contract prefixes to every non-conformant entry. Additive only — existing tags are never removed. Default is a dry-run report. |
| `--limit / -l` | `0` | Cap the number of LISTED rows (`0` = list all). The scan always covers the whole store. |
| `--json` | `false` | Emit the report as JSON (for scripting / CI). |

Heal policy (idempotent by construction — a second `--apply` run heals nothing): missing `vesma:*` → `vesma:legacy`; missing `agent:*` → `agent:user`; missing `project:*` → the row's `project` column value slug-normalized (lowercase, spaces → hyphens), or `project:unsorted` when the column is empty.

### Example

```bash
# Report only (default)
vesma tags audit

# Heal the store
vesma tags audit --apply
```

---

## `workflow`

Manage the workflow lifecycle of a memory through the server-enforced state machine (`open`, `in-progress`, `blocked`, `resolved`, `done`, `withdrawn`). The state machine and its guardrails live in `MemoryManager`; the CLI only translates violations into a red error line and exit code 1.

### `workflow get`

Show the current workflow status and lock owner for a memory.

```text
vesma workflow get MEMORY_ID
```

### `workflow set`

Transition a memory's workflow status.

```text
vesma workflow set MEMORY_ID --to STATUS --actor ACTOR [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `MEMORY_ID` (positional) | — | Target memory id. |
| `--to` | — (required) | Target status: `open`, `in-progress`, `blocked`, `resolved`, `done`, `withdrawn`. |
| `--actor` | — (required) | Free-form actor id (Phase 1 weak identity). |
| `--reason` | `""` | Human-readable reason. Required with `--force`. |
| `--force` | `false` | Override a lock held by another actor (requires `--reason`). |
| `--config / -c` | — | Path to `config.yaml`. |

### `workflow history`

Show the workflow transition audit log for a memory (newest first).

```text
vesma workflow history MEMORY_ID [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `MEMORY_ID` (positional) | — | Target memory id. |
| `--limit` | `50` | Max rows to show (newest first). |
| `--config / -c` | — | Path to `config.yaml`. |

### Example

```bash
ID=550e8400-e29b-41d4-a716-446655440000

vesma workflow set "$ID" --to in-progress --actor tech-writer
vesma workflow get "$ID"
vesma workflow history "$ID" --limit 20
```

### Related

- MCP tool: [`vesma_workflow`](mcp-tools.md#vesma_workflow)

---

## `delete`

Soft-delete a memory: the row becomes a tombstone and disappears from every read surface (search, list, recall, mesh export). Its embed is removed and `derived_from` children are quarantined as lineage-broken. One hash-chained entry lands in the deletion journal — tamper-evident, verified by `vesma doctor`. **There is no undelete in Stage 1** — hard purge is a later stage.

```text
vesma delete MEMORY_ID [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `MEMORY_ID` (positional) | — | Target memory id. Required. |
| `--actor` | `owner-cli` | Operator identity recorded in the journal. |
| `--reason` | `""` | Why the memory is being deleted (journal). |
| `--yes` | `false` | Skip the typed confirmation (non-interactive scripts). |
| `--config / -c` | — | Path to `config.yaml`. |

Interactively the CLI prints a preview (title/content, workflow status, project/agent) and asks you to **type the memory id** to confirm. A non-interactive stdin without `--yes` is refused. An already-tombstoned id is an idempotent no-op, not an error.

Exit codes: `0` deleted (including the idempotent no-op) · `1` unknown id, confirmation mismatch/abort, or a manager refusal.

### Example

```bash
vesma delete 550e8400-e29b-41d4-a716-446655440000 --reason "superseded by 814af2b0"
vesma delete "$ID" --yes   # scripted deletion
```

---

## `reown`

Operator-only command (off the MCP plane): reassign a memory's ownership to another agent. Motivation — board cards created before 6.10.0 under a legacy identity (`agent:tech-lead`): a live token cannot mutate such rows (`vesma_workflow set` refuses even with force — ownership ≠ lock), so the operator reassigns the row instead of replacing the identity.

```text
vesma reown MEMORY_ID --agent SLUG --reason TEXT
```

| Option | Default | Description |
|--------|---------|-------------|
| `MEMORY_ID` (positional) | — | Target memory id. |
| `--agent` | — | New owner — a slug from the `agent:` namespace. Required. |
| `--reason` | — | Why the row is reassigned. Required — lands in the audit log verbatim: never put secrets (tokens, keys) in it. |
| `--config / -c` | — | Path to `config.yaml`. |

Rules:

- Only the `agent:` tag is rewritten (old removed, new minted); `project:` / `vesma:` / `specialist:` / `task:` and free-form tags pass through untouched.
- Tombstoned rows and unknown ids refuse loudly (exit 1).
- Off-plane admin path (W3, ADR-0050 §4): the on-plane namespace gates do not run here by design — the approved administrative loophole for legacy rows, not a bypass of plane gates.
- Reowning to the current owner is a no-op (exit 0, nothing written). After a reown, `vesma_workflow set` works under the new owner.

Exit codes: `0` reassigned or no-op · `1` refusal (unknown id, tombstoned row, validation error).

### Example

```bash
vesma reown 550e8400-e29b-41d4-a716-446655440000 --agent harness-new --reason "legacy board hygiene, hand over to live team"
```

---

## `stats`

Show Vesma health counters and key paths.

```text
vesma stats [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--config / -c` | — | Path to `config.yaml`. |

### Output keys

| Key | Meaning |
|-----|---------|
| `status` | Always `ok` (liveness signal) |
| `version` | Vesma version of the running server (e.g. `6.1.0`) |
| `data_dir` | Resolved data directory |
| `vault_path` | Resolved vault directory |
| `total` | Total memory count (any status) |
| `by_status` | Dict of `raw` / `processing` / `processed` / `published` / `archived` |
| `vectors` | Number of vectors in the local vector index (`vectors.db`) |

### Example

```bash
vesma stats
# status: ok
# version: 6.0.0
# data_dir: /home/you/.vesma/data
# vault_path: /home/you/.vesma/vault
# total: 142
# by_status: {'raw': 5, 'processing': 0, 'processed': 12, 'published': 120, 'archived': 5}
# vectors: 120
```

---

## `fts`

FTS5 index maintenance — a subcommand group with one verb: `rebuild`.

```text
vesma fts rebuild
```

The former positional form (`vesma fts ACTION`) is unchanged — the `rebuild` spelling is identical. Bare `vesma fts` shows the subcommand help; an unknown verb is a usage error (exit 2).

### Example

```bash
vesma fts rebuild
# ✓ FTS5 index rebuilt: 142 rows indexed
```

---

## `processor`

Background processor (knowledge pipeline) control — a subcommand group: inspect the queue, run a manual pass, or start / stop the background loop.

```text
vesma processor status|run|start|stop
```

| Subcommand | Description |
|------------|-------------|
| `status` | Queue depth, last processed timestamp, running flag. |
| `run` | One synchronous pipeline pass (cluster → synthesize → quality gate → publish). |
| `start` | Start the background processor. |
| `stop` | Stop it. |

The `run` summary reports `clusters`, `synthesized`, `published`, and `failed_quality_gate` counts.

The former positional form (`vesma processor ACTION`) is unchanged — the verb spellings are identical. Bare `vesma processor` shows the subcommand help; an unknown verb is a usage error (exit 2).

### Example

```bash
vesma processor run
#   clusters: 3
#   synthesized: 3
#   published: 2
#   failed_quality_gate: 1
```

### Related

- HTTP equivalent: [`POST /process`](http-api.md#post-process--run-end-to-end-pipeline)

---

## `reindex`

Rebuild the vector index for all published memories — re-embeds every `published` entry and upserts it into `vectors.db`. Use after enabling embeddings or switching embedding models.

```text
vesma reindex [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--batch-size / -b` | `100` | Batch size for embedding. |
| `--config / -c` | — | Path to `config.yaml`. |

### Example

```bash
vesma reindex --batch-size 50
#   total: 120
#   indexed: 120
#   failed: 0
```

---

## `filter`

Run the Context Filter (M10) on a memory and print the clean content plus reduction stats. With `--all`, re-runs the filter over every memory and reports aggregate counts.

```text
vesma filter [MEMORY_ID] [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `MEMORY_ID` (positional) | — | Memory to filter. Omit when using `--all`. |
| `--profile / -p` | auto-detected | `log`, `terminal`, `code`, `docs`, `web`, or `default`. |
| `--budget / -b` | — | Token budget for truncation. |
| `--all` | `false` | Re-run the filter on ALL memories; existing `clean_content` is overwritten with fresh filter output. |
| `--config / -c` | — | Path to `config.yaml`. |

> Re-filtering with a different profile produces different `clean_content`. The filter is idempotent only when the same profile is used.

### Example

```bash
vesma filter 550e8400-e29b-41d4-a716-446655440000 --profile terminal
# ✓ Filtered: 550e8400-e29b-41d4-a716-446655440000
#   profile: terminal
#   clean_content:
#   ...
```

### Related

- [context-filter.md](context-filter.md) — profiles, pipeline stages, auto-filter behaviour
- MCP tool: [`vesma_filter`](mcp-tools.md#vesma_filter)

---

## `backfill-embedding-ids`

Stamp `memories.embedding_id` from the vector store (search v2, issue #313). Pre-v2 writes never set the column — the vector leg still RESOLVED by memory id and worked, so the column is diagnostics, not a lookup key. Idempotent; every write from search v2 on is stamped automatically.

Dry run by default: run without `--apply` first, review the counts, then re-run.

```text
vesma backfill-embedding-ids [--apply]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--apply` | `false` | Write the stamps. Without it the command only reports the counts. |
| `--config / -c` | — | Path to `config.yaml`. |

Output: `vectors in store` / `missing embedding_id` / `stamped` / `already set (skipped)`. Exit code `0` in both modes (the dry run is a preview, not a failure).

### Example

```bash
vesma backfill-embedding-ids             # dry run — counts only
vesma backfill-embedding-ids --apply     # stamp
```

---

## `edge-stats`

Maintenance surface for the `edge_stats` feedback table (used/rejected capture, ADR-0030 A0). The former bare form (`vesma edge-stats`, which ran `stats`) now shows this help — spell the subcommand.

### `edge-stats stats`

Read-only report: rows per kind against the global cap, whether feedback capture is currently enabled, and the last-purge stamp. Pair with `purge` when the table approaches the cap. Exit code `0`.

### `edge-stats purge`

Drop the OLDEST rows past an explicit `--keep-last` retention — the one operator path that may shrink the append-only table. Runs as a single maintenance transaction and stamps the purge into the meta audit trail. There is NO automatic eviction: once the global cap is reached, capture stays dropped until an operator purges.

```text
vesma edge-stats purge --keep-last N [--apply]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--keep-last / -k` | — | Required. The NEWEST N rows survive, everything older is dropped. No default retention by design — an operator states it explicitly. |
| `--apply` | `false` | Execute the purge. Default is a dry run reporting what would be dropped. |
| `--config / -c` | — | Path to `config.yaml`. |

Exit codes: `0` stats / dry run / purge · `1` missing `--keep-last` or a negative value.

### Example

```bash
vesma edge-stats stats
vesma edge-stats purge --keep-last 100000          # dry run
vesma edge-stats purge --keep-last 100000 --apply  # executes
```

---

## `serve`

Start the Vesma HTTP API server (FastAPI / Uvicorn).

```text
vesma serve [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--host` | `settings.api.host` (127.0.0.1) | Bind address. |
| `--port` | `settings.api.port` (8787) | Bind port. |
| `--log-file` | — | Override the config log-file path; passing it enables file logging. |
| `--config / -c` | — | Path to `config.yaml`. |

The server uses `uvicorn[standard]` (HTTP/1.1 + WebSockets). The number of workers comes from `settings.runtime.uvicorn_workers`.

> **Security.** The default bind is `127.0.0.1`. Do not expose this port to a public network without putting a reverse proxy with authentication in front. See [security.md](../admin/security.md).

### Mesh server (native wiring)

When `mesh.enabled` is `true` in the config, `vesma serve` additionally starts the `MnemosCore` gRPC server on the configured Unix socket **in the same process**, next to the HTTP API — the `mnemos-mesh` binary dials that socket. Startup logs one line: `mesh server listening on <path>`. On `SIGINT`/`SIGTERM` uvicorn drains the HTTP side first, then the gRPC server drains (2 s grace) and removes its socket file.

```yaml
mesh:
  enabled: true
  socket_path: /run/vesma/core.sock
  # Group access for shared-volume deployments (Kubernetes fsGroup,
  # compose `user: <uid>:<gid>`): socket 0660 / dir 0770 instead of the
  # owner-only 0600 / 0700, so the mesh binary can dial the socket as a
  # different uid in the same gid.
  socket_group_access: true
```

With `mesh.enabled: false` (the default) the command behaves exactly as before — uvicorn only.

#### Mesh TCP leg (optional, W2.5 dual-mode)

When `mesh.tcp.enabled` is `true` (requires `mesh.enabled: true`), the **same** gRPC server additionally listens on TCP with mesh-CA mTLS (ADR-0019): every caller must present a client certificate chaining to the mesh CA (`RequireAndVerifyClientCert`) — anonymous TLS is rejected at the handshake. Startup logs one line: `mesh tcp leg listening on <bind>:<port>`. A failed bind crashes the process (fail-fast, ADR-0019 amendment 3c — there is deliberately no k8s probe on 8790). The default `bind: 127.0.0.1` is Phase 1 (sidecar); Phase 2 (standalone mesh) opens `0.0.0.0` plus a NetworkPolicy ingress rule as an explicit operator action.

```yaml
mesh:
  enabled: true
  tcp:
    enabled: true          # default false — no TCP port at all when off
    port: 8790             # 0 = ephemeral (tests/diagnostics only)
    bind: 127.0.0.1
    tls:
      # Chart-facing key (ADR-0019 amendment 3d/3e): the name of the
      # k8s Secret holding the mnemos-core identity leaf
      # (mnemos-core-grpc-tls, common mesh CA). Informational for the
      # process itself — it only reads the mounted files below.
      existing_secret: mnemos-core-grpc-tls
      # Mounted PEM paths (from that Secret) — deployment contract:
      cert_file: /etc/vesma/mesh-tls/tls.crt   # mnemos-core identity leaf
      key_file: /etc/vesma/mesh-tls/tls.key
      ca_file: /etc/vesma/mesh-tls/ca.crt      # mesh CA — client-cert trust root
```

Optionally pin the mesh node's client-cert fingerprint per peer (`federation.peers.<id>.mtls_cert_fingerprint`, format `sha256:<hex>` of the DER leaf) — symmetric to the mesh's peer leg; a valid mesh-CA certificate from a different node is then refused with `PERMISSION_DENIED`.

### Examples

```bash
# Default bind
vesma serve

# LAN bind (dev box on your home network)
vesma serve --host 0.0.0.0 --port 8000

# Custom config
vesma serve --host 127.0.0.1 --port 9000 --config /etc/vesma/config.yaml

# Enable file logging without touching the config file
vesma serve --log-file ~/.vesma/logs/serve.log
```

The full HTTP API surface is documented in [http-api.md](http-api.md). The Swagger UI is served at `http://HOST:PORT/docs`.

---

## `meta-poll`

Run one federation metadata poll pass now (S2 phase 2, poll-first metadata sync). This is the same path the background loop runs per tick — executed once, in the foreground, with a per-peer summary — for manual runs and diagnostics.

```text
vesma meta-poll [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--peer` | all poll targets | Poll only this peer id (must be a configured `meta_poll` target). |
| `--config / -c` | — | Path to `config.yaml`. |

Per peer, the command shells out to the mesh CLI (`mnemos-mesh sync-meta --config <mesh.yaml> --peer <id> --json [--since <rev>]`), parses the JSON page, and imports the records in-process through the gated upsert (`upsert_index_entries` with `sender_peer_id`): no-federate tag, title blocklist, origin-mutation guard and LWW conflict resolution all apply. **Metadata-only**: the poll path touches `federation_index` and the poll watermark table, never `memories` or the pipeline. Each successful pass prints a line like:

```text
✓ peer=vesma-B fetched=12 accepted=10 rejected_by_gate=1 stale=1 pages=1 latest_rev=47
```

Exit code is `1` when any polled peer failed (non-zero CLI exit, broken JSON, timeout) — the failure is recorded in `federation_poll_state.last_error` and retried on the next pass; the watermark (`since_rev`) only advances on success.

### Background loop (`federation.meta_poll`)

The background poller runs inside `vesma serve` as an asyncio task and is **default-off** — a config without the `meta_poll` key parses unchanged and the process behaves bit-for-bit as before (S1 / S2 phase 1).

```yaml
federation:
  meta_poll:
    enabled: true                      # default false — opt-in
    interval_seconds: 300              # default 300; clamped to [60, 86400]
    peers: all                         # "all" (every federation.peers key) or an explicit list
    mesh_config_path: /etc/vesma/mesh.yaml  # REQUIRED when enabled (passed as --config to the CLI)
    mesh_bin: mnemos-mesh              # binary name (PATH) or absolute path
```

Notes:

- `enabled: true` without `mesh_config_path` is a config error (startup fail-fast). An explicit `peers` list referencing an unknown peer id is also a config error — a typo must never become a silently skipped peer.
- The per-peer watermark is persisted after every successfully imported page, so a restart (or crash) mid-peer resumes exactly after the last consumed row; the next request carries `--since <watermark>`. `has_more: true` pages chain immediately (up to 10 pages per peer per tick).
- One peer's failure never stops the loop: it is logged at INFO, written to `federation_poll_state.last_error`, and the peer is retried on the next tick (the interval is the backoff).
- With `runtime.uvicorn_workers > 1` every worker process runs its own poller — imports are idempotent (LWW), so this is redundant fetches, never corruption; `serve` prints a warning.

---

## `fetch`

S2 lazy fetch, explicit: pull full records from an origin peer. The index mirror carries metadata only; this command resolves each `--id` to its origin peer (federation index), shows the plan, asks for an interactive `y/N` confirmation (or `--yes`), pulls the compact records through the mesh CLI, and imports them in-process through the same path WriteMemory uses (ACL, duplicate gate, moderation, secrets scanner). Requires `federation.fetch.mesh_config_path` in the config.

```text
vesma fetch --id fed:<agent>:<uuid> [--id ...] [--yes]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--id` | — | Federation record id (`fed:<agent>:<uuid>`); repeat for multiple records. |
| `--yes` | `false` | Skip the interactive confirmation. Required when stdin is not a TTY. |
| `--config / -c` | — | Path to `config.yaml`. |

The summary line reports `fetched / imported / duplicates / gated / not_found / skipped / errors`. Policy refusals of the import gate (`gated`) are warnings, not failures — the fetch itself succeeded. Every id resolving to a local skip prints an explicit "nothing to fetch" verdict (exit 0), so a script never mistakes a skip for a silent success.

Exit codes: `0` fetched/imported, all-gated, or an all-skips no-op · `1` no `--id` given, `federation.fetch.mesh_config_path` unset, mesh federation unavailable in this install (missing gRPC stubs), declined/impossible confirmation, resolution failure, or any record failed to fetch/import.

### Example

```bash
vesma fetch --id fed:codey:1e2d3a4b-0000-4000-8000-000000000001 --yes
```

---

## `sync`

Federation Phase 0 batch sync — move shared projects between two vesma instances as file-based batches. Operator-curated, offline, no network call by vesma itself (transfer is out-of-band: rsync / scp / shared volume). Full guide: [sync.md](sync.md).

### `sync export`

Write the shared projects (config `federation.shared_projects`, or an explicit `--shared-projects` list) to `--output` as one compact `vesmaro.federation.v1` payload — moderation-filtered, secrets-redacted, PII-anonymized.

```text
vesma sync export [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--output / -o` | `vesma-sync.json` | Output file path (absolute recommended). |
| `--encrypt` | `false` | AES-256-GCM. Passphrase read from the `VESMA_EXPORT_PASSPHRASE` env var. |
| `--shared-projects` | config value | Space- or comma-separated project slugs to sync (overrides the config). |
| `--dry-run` | `false` | Build the payload and print the summary; do NOT write the file. |
| `--config / -c` | — | Path to `config.yaml`. |

### `sync import`

Merge a compact payload on the RECEIVING instance — idempotent by record id, so re-importing the same file is a no-op and retries after a partial run are safe.

```text
vesma sync import SOURCE [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `SOURCE` (positional) | — | Compact payload file to import. Required. |
| `--passphrase-env` | `VESMA_EXPORT_PASSPHRASE` | Name of the env var holding the decryption passphrase. |
| `--dry-run` | `false` | Validate without writing. |
| `--config / -c` | — | Path to `config.yaml`. |

Exit codes: `0` export/import clean (a dry run is also `0`) · `1` refused export (e.g. no shared projects configured), or any per-record import errors.

### Example

```bash
vesma sync export --shared-projects project-a project-b --encrypt
# scp vesma-sync.json peer:
vesma sync import ./vesma-sync.json
```

---

## `mcp-server`

Start the Vesma MCP server over **stdio** for VS Code Copilot (or any MCP-aware client).

```text
vesma mcp-server [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--config / -c` | — | Path to `config.yaml`. |

The server speaks JSON-RPC 2.0 over stdin/stdout. There is no TCP port. The process blocks until EOF or `Ctrl+C`.

### Examples

```bash
# Direct invocation (for debugging)
vesma mcp-server

# With auto-collect mode
VESMA_AUTO_COLLECT=1 vesma mcp-server

# From VS Code (mcp.json snippet)
```

```jsonc
{
  "servers": {
    "vesma": {
      "type": "stdio",
      "command": "vesma",
      "args": ["mcp-server"]
    }
  }
}
```

See [mcp-tools.md](mcp-tools.md) for the full tool list and [integration-guide.md](integration-guide.md) for the harness wiring.

---

## `mcp-bridge`

Run the stdio<->HTTP MCP bridge — the transport front of the hub plugin's command connector (the one-organism wave). Every MCP request the harness sends over stdio is forwarded to the loopback injector plane and the answer is relayed back untouched: an identity carrier — no auth of its own, no body mutation, loopback-only target guard.

```text
vesma mcp-bridge [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--config / -c` | — | Path to `config.yaml`. |

The upstream comes from `VESMA_URL` (default `http://127.0.0.1:8789/mcp/`); any non-loopback target is refused at startup — the bridge ships the harness token to its target, so an off-box target would exfiltrate it. The harness token rides the `VESMA_TOKEN` env or `VESMA_TOKEN_FILE` (a `VESMA_TOKEN=...` line; default `~/.secrets/vesma-zcode.env`) — never argv, never a file this command writes. Tools-only forwarding: `tools/list` and `tools/call` relay 1:1.

### Examples

```bash
# What the hub plugin's vesma-connector.sh execs after ensure + version sync
VESMA_URL=http://127.0.0.1:8789/mcp/ vesma mcp-bridge
```

See [mcp-tools.md](mcp-tools.md) for the tool list. The canonical sync-on-connect shim lives upstream at `integrations/mcp/vesma-connector.sh` and is bundled per flavor in the [vesmaro/agent-plugins](https://github.com/vesmaro/agent-plugins) hub (`plugins/vesma/<flavor>/mcp/vesma-connector.sh`).

---

## `migrate from-ai-brain`

One-shot migration from a legacy `ai-brain` install (M13).

```text
vesma migrate from-ai-brain [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--source` | `~/.ai-brain` | Legacy ai-brain data directory (must contain `ai_brain.db`). |
| `--vault` | `~/brain-vault` | Legacy ai-brain vault directory (Obsidian mirror). |
| `--dry-run` | `false` | Show what would be migrated, write nothing. |
| `--config / -c` | — | Path to `config.yaml`. |

The migrator:

- Translates legacy `source` values (e.g. `telegram` → `mcp`).
- **Patches the tag contract** — every legacy entry gets `project:legacy`, `agent:unknown`, `vesma:legacy` added if missing.
- Preserves the original `status` (`raw` / `processing` / `processed` / `published` / `archived`).
- Migrates `content_ru` / `content_en` columns into `metadata` (no data loss).
- Migrates `parent_ids` into `metadata.parent_ids`.

### Examples

```bash
# Dry run first (recommended)
vesma migrate from-ai-brain --dry-run

# Real run with default paths
vesma migrate from-ai-brain

# From a tarball restore
vesma migrate from-ai-brain --source /tmp/restore/.ai-brain --vault /tmp/restore/brain-vault
```

Output is a one-line summary:

```text
✓ Memories migrated: 1 247
✓ Vault files migrated: 1 247
```

If you see `Errors: N`, the `summary.errors` list (printed to stderr at DEBUG level) tells you which rows failed. They are typically schema-corrupt rows that you can ignore or fix by hand in SQLite.
---

## `migrate-store`

Move a 5.x store to the 6.0 layout: `vesma.db`, canonical `vesma:*` tags, `project:vesma` slug, `vesma:` config section, home `~/.vesma/` (ADR-0044). **Explicit-only**: both `--from` and `--to` are required — discovery never picks a store for you. **Dry-run by default**: without `--apply` the command prints the plan (paths and counters) and writes nothing. Safety gates on `--apply`: a SQLite backup-API snapshot is taken and verified first; a live socket or a held database lock is a loud refusal; the `mnemos:no-federate` trust marker stays byte-stable (never rewritten); the report prints paths and numbers only, never record contents. Re-running on an already-migrated store is a LOUD REFUSAL (exit code 7, `AlreadyMigratedError` — pinned by the store-migration tests), never a silent second mutation. Every `--apply` unconditionally re-mints the destination instance identity (ADR-0058 §4 — a new store home is a new instance; the opt-out flag was rejected by the archcom): the report prints the identity rebind `old → new`, and the price is announced on stdout — agent tokens bound to the old id (`aud=<old>`) are invalidated until the token rotator runs.

### Options

| Option | Description |
|---|---|
| `--from PATH` | **Required.** Explicit source store home (e.g. `~/.mnemos`, or the 6.0-era `~/.local/share/vesma/core`). |
| `--to PATH` | **Required.** Explicit target store home (6.0 layout, e.g. `~/.vesma`). Must not exist at all — any pre-existing target (even an empty directory) is refused at plan time. |
| `--apply` | Write the migration. Without it: read-only plan. |
| `--json` | Machine-readable report (paths and numbers only). |

### Example

```
$ vesma migrate-store --from ~/.mnemos --to ~/.vesma          # plan only
$ vesma migrate-store --from ~/.mnemos --to ~/.vesma --apply  # execute (a second run refuses with exit 7)
```

### Related

- [Store migration ADR](../../project/adr/0044-store-migration.md)
- [Migration runbook](../admin/runbooks/migrate.md)

---

## `export`

Write a portable backup of the store: JSON (metadata; compactable with federation payloads) or a full SQLite snapshot — optionally compressed (`gzip` / `zstd`) and encrypted (AES-256-GCM). Tombstoned rows are INCLUDED (the CLI is an operator surface: round-trip fidelity, Stage 1 delete). Full guide: [export-import.md](export-import.md).

```text
vesma export [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--output / -o` | `vesma-export.json` | Output file path. |
| `--format / -f` | `json` | `json` or `sqlite`. |
| `--compress` | `none` | `none` / `gzip` / `zstd`. |
| `--encrypt` | `false` | AES-256-GCM. Without `--passphrase-file` the passphrase is prompted (hidden, confirmed). |
| `--passphrase-file` | — | Read the passphrase from this file. |
| `--project` / `--agent` | — | Filter by project / agent slug. |
| `--status` | — | Filter by memory status: `raw` / `processing` / `processed` / `published` / `archived`. |
| `--tags` | — | Comma-separated tags. `mnemos:` is accepted as an input alias for the canonical `vesma:` prefix. |
| `--since` / `--until` | — | Only memories created/updated after/before this ISO date. |
| `--dry-run` | `false` | Validate inputs and filters without writing. |
| `--config / -c` | — | Path to `config.yaml`. |

Exit codes: `0` exported or dry run · `2` an invalid `--since` / `--until` date (parameter error).

### Example

```bash
vesma export -o backup.json --project vesma --status published
vesma export -o snapshot.sqlite -f sqlite --compress zstd --encrypt --passphrase-file ~/vesma-export-pass
```

---

## `import`

Import memories from an export file. **Merge is the safe default**: idempotent by record id, `--overwrite` refreshes rows that already exist. **Restore DELETES everything first** — it refuses to run without `--confirm`, and `--backup-dir` takes a safety snapshot of the current DB before the clobber. Options may appear before or after the positional file (plain command — options and the argument interleave freely).

```text
vesma import SOURCE [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `SOURCE` (positional) | — | Export file to import. Required. |
| `--mode / -m` | `merge` | `merge` (idempotent) or `restore` (destructive). |
| `--overwrite` | `false` | Update existing memories in merge mode. |
| `--confirm` | `false` | Confirm destructive restore (required for restore mode). |
| `--dry-run` | `false` | Validate the file without writing. |
| `--passphrase-file` | — | Read the decryption passphrase from this file. |
| `--backup-dir` | — | Backup the current DB here before a restore. |
| `--trusted-restore` | `false` | Operator asserts the export is a trusted self-backup: canon-line server-minted keys (checkpoint stamps, canon envelopes, canon warnings) are kept verbatim. Default is UNTRUSTED input — those keys are stripped from every row, so a forged checkpoint dedup key or canon envelope can never land as if the server had minted it. |
| `--config / -c` | — | Path to `config.yaml`. |

Exit codes: `0` imported / dry run · `1` restore without `--confirm`, or any per-record import errors (the first ten are printed).

### Example

```bash
vesma import ./backup.json --dry-run
vesma import ./backup.json                    # merge (idempotent)
vesma import ./backup.json -m restore --confirm --backup-dir ~/vesma-pre-restore
```

---

## `auth`

Manage API auth tokens and TOTP 2FA (ADR-0014). Two sub-groups: `auth token` (bearer tokens) and `auth totp` (second factor). Token secrets are stored hashed in the SQLite DB next to your memories.

### `auth token create`

Mint a new bearer token and print it **once**.

| Option | Default | Description |
|--------|---------|-------------|
| `--name / -n` | — | Human-readable label. |
| `--expires / -e` | — | ISO-8601 expiry, e.g. `2027-01-01`. Naive dates are normalised to UTC. |
| `--no-totp` | `false` | Create a token usable directly as a bearer without the login/verify/session flow (sets `totp_required=false`). By default tokens require TOTP. |
| `--config / -c` | — | Path to `config.yaml`. |

### `auth token list`

List all tokens — IDs and metadata only, never secrets.

### `auth token revoke TOKEN_ID`

Permanently revoke a token (positional `TOKEN_ID` argument).

### `auth totp`

| Subcommand | Required options | Purpose |
|------------|------------------|---------|
| `enroll` | `--token-id` | Generate a TOTP secret and print the provisioning URI + optional ASCII QR. Requires `VESMA_API__TOTP_MASTER_KEY` to encrypt the secret. |
| `disable` | `--token-id` | Remove the TOTP secret from a token (disables 2FA for it). |
| `test` | `--token-id`, `--code` | Verify a 6-digit code against the enrolled secret (operator smoke-test). |

### Example

```bash
vesma auth token create --name "laptop" --expires 2027-01-01
# ✓ Token created:
#   token_id : 7c9e6679-7425-40de-944b-e07fc1f90ae7
#   bearer   : <plaintext token — store it now, it will not be shown again>
```

---

## `agent-token`

Manage W3 AgentGateway tokens (ADR-0018-T §5): short-lived Ed25519-signed tokens agents use to authenticate to federation peers. `issue` mints one (plaintext shown once), `rotate` replaces a live token with a grace window, `revoke` denylists immediately, `list` shows metadata only — no token values exist to leak. The signing key is created on first use under the data dir (override: `federation.agent_token_key_path`).

### `agent-token issue`

```text
vesma agent-token issue --agent ID --node ID [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--agent` | — | Agent (harness) id — the token sub. Required. |
| `--node` | — | Gateway node id — the token aud (node binding). Required. |
| `--scope` | `read` | Comma-separated grants: `read`, `rw`, `project:<slug>` (narrows the token). |
| `--ttl-hours` | `8` | Token TTL in hours; max 24 (TM §3). |
| `--config / -c` | — | Path to `config.yaml`. |

Only the signed plaintext is printed — the store keeps issuance metadata only. Copy it now (0600 file, never in env vars or CLI args); it will not be shown again. The `token` line is soft-wrapped: it stays one logical line for scripted extraction.

### `agent-token rotate`

```text
vesma agent-token rotate --agent ID [--grace-minutes N]
```

Issues a fresh token for `--agent` (new jti) and lets the OLD one keep working for `--grace-minutes` (default 5, TM §5) so in-flight jobs finish — after the window the old jti is denylisted. Prints the new plaintext once. The standard key-hygiene operation; run it per agent regularly.

### `agent-token revoke`

```text
vesma agent-token revoke (--jti ID | --agent ID)
```

Instant denylist write (TM §5) — the emergency kill switch; a revoked jti is rejected on sight, no grace window. Exactly one of `--jti <id>` (a single token) or `--agent <id>` (every live token of that agent) must be given: passing both is refused loudly, not silently resolved.

### `agent-token list`

```text
vesma agent-token list [--json]
```

Audit view: jti, agent, node/aud, scope, iat, exp, status (`live` / `grace` / `grace-expired` / `expired` / `revoked`). The table truncates long jtis to fit the terminal; `--json` prints one complete JSON object per line (JSONL, script-friendly) — use it to feed an exact `--jti` to `revoke`.

Exit codes: `0` success · `1` errors — signing-key error, issuance/rotation error, unknown or already-revoked jti, missing or conflicting revoke selectors.

### Example

```bash
vesma agent-token issue --agent codey --node gw-1 --scope read,project:vesma
vesma agent-token list --json
vesma agent-token rotate --agent codey --grace-minutes 10
vesma agent-token revoke --agent codey   # compromise response: all live tokens
```

---

## `integration`

Deploying and verifying the Vesma integration pack (instructions, skills, prompts, MCP registration) into agent harnesses detected on the machine (ADR-0035). `detect` prints the found harnesses and their paths; `setup`, `update` and `uninstall` support `--dry-run`, and every verb accepts `--home` for cross-environment installs. The full guide with examples lives in the [integration guide](integration-guide.md).

```text
vesma integration detect [--home PATH]
vesma integration setup [OPTIONS]
vesma integration update [--target NAME] [--dry-run] [--home PATH]
vesma integration verify [--target NAME] [--home PATH]
vesma integration uninstall [--target NAME] [--dry-run] [--home PATH]
```

| Subcommand | Purpose |
|------------|---------|
| `detect` | Print detected agent harnesses and their deploy paths. Read-only — the pre-flight before `setup` / `update`; also how you check what a `--home` override sees. |
| `setup` | The full host deployment in ONE prompt-free pass: pack files into ALL detected harnesses + MCP registration + agent MCP wiring. Idempotent — re-running refreshes stale files without duplicating. A failure on one target is reported loudly and never blocks the remaining targets (#448). Exits `3` on the A1 carrier gate (see below). |
| `update` | Update already-deployed files to the current pack version; by the version stamp, only files carrying an outdated stamp are touched. Exits `3` on the A1 carrier gate (see below). |
| `verify` | Compare deployed files against the shipped pack: `installed` (version) / `stale` / `missing`. Exit 0 when all current, 1 when any stale or missing. Health gate for the pack alongside `doctor`. |
| `uninstall` | Remove ONLY files carrying the pack's version stamp (both generations); user-created files are never deleted. Also unregisters the pack's MCP-server entry (foreign entries are never touched). |

`setup` options:

| Option | Default | Description |
|--------|---------|-------------|
| `--target / -t <name>` | all detected | Deploy only the named harness(es); repeatable (`all` accepted). |
| `--dry-run` | `false` | Show what would be deployed without writing. |
| `--no-mcp` | `false` | Skip MCP server registration. |
| `--no-wire-agents` | `false` | Skip agent MCP wiring entirely. |
| `--select a,b` | — | Narrow agent wiring to the named agents. |
| `--precise` | `false` | Use individual `vesma/vesma_*` tool names instead of the `vesma/*` wildcard. |
| `--home <dir>` | `~` | Deploy into an alternate home directory (cross-environment installs). |

`update`, `verify` and `uninstall` share the same `-t/--target`, `--dry-run` (except `verify`) and `--home` options with identical semantics.

**The A1 carrier gate (exit 3, `setup` and `update`).** When a live plugin carrier owns a surface, the CLI never writes beside it. A carrier OLDER than this release — or one whose freshness cannot be PROVEN (an unreadable manifest, or a cross-scheme version line; the report says «freshness unknown», never «older than the release») — refuses the run with a redirect report naming the surface, the carrier (version, home) and the exact owning-channel command, and the command exits `3`. Nothing is auto-executed: `plugin-sync install` refreshes the zcode harness cache; the synced vscode/copilot plugin stores are refreshed by the agent-plugins hub release train (no local vesma command refreshes them). The carrier probe behind the gate is machine-wide: the served home, its distrobox siblings (`~/.distrobox/*/home`) and the extras in `VESMA_INTEGRATION_EXTRA_HOMES` — read-only.

```bash
# The pre-flight: what is detected and where the pack would deploy
vesma integration detect

# Full host deployment (files + MCP + agents), no prompts
vesma integration setup

# Show the deployment without writing
vesma integration setup --dry-run

# Only the named harnesses
vesma integration setup --target copilot --target zcode

# Verify after a package upgrade
vesma integration verify

# Refresh stale pack files
vesma integration update --dry-run

# Remove the pack (version-stamped files only)
vesma integration uninstall --dry-run
```

---

## `completion`

Install shell completion for the `vesma` CLI. Vesma ships its own completion engine (the hidden `vesma __complete` command): the installer writes per-shell scripts that introspect the live command tree, so commands, nested subcommands (any depth), option names and option/enum values all complete **with descriptions**. Descriptions are rendered by zsh and fish; bash's readline cannot render descriptions at all, so bash completes values only.

With no arguments it auto-detects the current shell from `$SHELL`, writes the completion script to `~/.vesma/completion/vesma.<shell>`, and adds a single guarded `source` line to your rc file (`~/.bashrc` / `~/.zshrc` — put it after `compinit`; fish auto-sources its completions directory). The scripts are bound to the program name you invoked (`vesma`) plus legacy aliases that exist on PATH (`vesma`, and `vesma` when installed), so Tab works for every way you call the binary. Idempotent — every run rewrites the scripts and keeps exactly one canonical source line, migrating away ALL legacy forms: old `eval "$(… --show-completion …)"` lines, pre-rebrand `vesma.bash`/`vesma.bash` one-liners and `if [ -f … ]; then source …; fi` blocks, and stale marker comments.

Integrity guarantees: rc edits are block-aware and validated. The legacy migration operates on whole shell constructs — a matched `if …; then` line removes the entire if/then(/else)/fi block, and orphaned control lines (`fi`, `then`, `else`, `done`) left behind by older partial edits are cleaned up too, so a half-removed legacy block can no longer abort parsing of the rest of your rc (a non-parsing rc silently disables everything below the break, completion included). After every rc write the result is checked with `bash -n` (or `zsh -n` when a zsh binary exists; fish needs no check) and the original content is restored verbatim if the file would not parse, with the installer exiting non-zero. `vesma doctor` reports the same damage as a Completion warning with the exact failing line number and text.

```text
vesma completion [SHELL] [OPTIONS]
```

| Argument / Option | Default | Description |
|-------------------|---------|-------------|
| `SHELL` (positional) | auto from `$SHELL` | `bash`, `zsh`, or `fish`. |
| `--show-instructions` | `false` | Print manual install steps for all supported shells; no files modified. |

### Example

```bash
vesma completion bash
# ✓ Installed bash completion → /home/you/.vesma/completion/vesma.bash
#   Source line added to /home/you/.bashrc
#   Restart your shell or run: source /home/you/.bashrc
```

After restarting the shell (zsh shown — descriptions render in the menu):

```zsh
vesma tags <TAB>
# validate  -- Validate tag contract across an existing vault.
# normalize -- Normalize project:/agent: tag case to lowercase across all memories.
# rename    -- Bulk rename tags matching `--from <prefix>` → `--to <prefix>`.
# audit     -- Scan for tag-contract non-conformance; optionally heal.
```

> Verify the installation anytime with `vesma doctor` — the "Completion" check passes when the script file exists, the rc file carries the canonical source line, and the script binds the primary program name; otherwise it warns with the exact fix command.

---

## `doctor`

Run Vesma health checks: config, data dir, vault, SQLite DB, vector store, MCP server registration, integration layer, shell completion, agent wiring, tag contract.

```text
vesma doctor [OPTIONS]
vesma doctor fix [--dry-run] [--json]
vesma doctor paths [--json]
vesma doctor service [--json]
vesma doctor heal [--apply] [--json] [--home PATH]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--json` | `false` | Emit results as JSON (for scripting / CI) instead of a table. |

Exit codes: `0` = all checks pass (checks reported as `skip` — not applicable to this machine — count as pass), `1` = one or more checks failed, `2` = warnings only.

> **The system twin and the root line.** The SAME pass is additionally registered as [`vesma system doctor`](#system) (visible, one module — two doors, no logic fork); the L1 `vesma doctor` stays the primary entry. Doctor never escalates and never switches targets by itself: under a root shell (euid 0) it still diagnoses the USER profile's paths as root resolves them, so the report opens with the G2 disambiguation line naming the resolved config + data root and pointing the SYSTEM profile (`/etc/vesma` + `/var/lib/vesma`) at `vesma system install/uninstall/update`. The line never appears in `--json` (the payload stays pure for scripts).

> `doctor` does not take `--config`; it reads the config from `$VESMA_CONFIG` (the 5.0–5.2 `VESMA_CONFIG` and 4.x `VESMA_CONFIG` spellings are no longer read as of 6.0.0) or the default search path (`./config.yaml`, `~/.vesma/config.yaml`).

### `doctor paths`

Shows every path Vesma uses, resolved from config and environment:

```bash
vesma doctor paths
# ── Paths ─────────────────────────────────────
#   Root          ~/.vesma
#   Config        ~/.vesma/config.yaml
#   Data dir      ~/.vesma/data
#   DB            ~/.vesma/data/vesma.db
#   Vault         ~/.vesma/vault
#   Logs          ~/.vesma/logs/vesma.log
#   Cache         ~/.vesma/cache
#   Completion    ~/.vesma/completion
#   MCP config    ~/.config/Code/User/mcp.json
```

Use this to verify the consolidated `~/.vesma/` layout after upgrade or migration. With `--json`, the paths object is emitted for scripting.

### `doctor service`

Service installation check (layout v1 §3.10, DR-01…DR-30): component manifests, venvs, the unit, the environment. **Read-only by contract**: a finding carries severity OK / WARN / FAIL and a ready fix command, and the doctor never executes fixes itself. Exit codes: `0` = all OK, `1` = one or more FAIL, `2` = warnings only. `--json` emits the findings for scripting / CI. The ADR-0058 hardening adds three checks: DR-28 unit origin discipline (a `vesma*` unit without the `vesma:generator=` stamp — born outside the installer), DR-29 manual restart policy (`Restart=always` + `StartLimitIntervalSec=0` on core-class units; the injector pattern is exempt by design, SEC-04), and DR-30 duplicate identity (one instance-id claimed by several store homes — a blocker-class WARN whose fix is `vesma migrate-store`).

```bash
vesma doctor service
vesma doctor service --json
```

### `doctor fix`

Auto-repairs WARN-level checks in place (stale integration → `integration update`, unwired agents → `vesma integration setup`, missing MCP registration → MCP setup); the affected checks are then re-run and the new status reported. `--dry-run` previews the fixes without executing them. `--json` reports the `fixed` / `fix_skipped` lists in the JSON payload.

```bash
# Preview only
vesma doctor fix --dry-run

# Apply fixes
vesma doctor fix

# CI: machine-readable verdict, no fixes
vesma doctor --json
```

> **Deprecated flag forms.** `vesma doctor --fix` and `vesma doctor --paths` still work (scripts may depend on them) but are hidden aliases of the `fix` / `paths` subcommands and print a one-line deprecation hint on stderr. Move to the subcommand spellings.

### `doctor heal`

Phase 2 self-heal: moves OUR stamped duplicate artifacts (`vesma-*` prefix + `vesma-integration` stamp) off the healable skill surfaces (`~/.agents/skills`, `~/.copilot/skills`, `~/.zcode/skills`) into a timestamped backup (`~/.local/share/vesma/backups/skills-prune-<UTC>`) when a live plugin carrier owns the layer. Dry-run preview by default — `--apply` executes the plan; `--json` emits the machine-readable plan/outcome; `--home` points the healer at an alternate home (cross-environment use; on two-home machines — a HOST home plus distrobox boxes — the probe sees the neighboring distrobox homes, but surfaces of a home outside the sweep are healed by running once per home with `--home` aimed at it). Hard boundaries: read-only by design for `mcp.json`, every MCP/config file and every vendor-state surface — a refusal there is a refusal, never an edit. Every report carries the "verify after restart" mark for surfaces live harnesses may have cached. Exit codes: `0` = healed, clean, or nothing-to-heal with no skips; `1` = refusals (mcp/config guard, fail-closed matrix, mutation provenance gate) or a verification defect with automatic rollback; `2` = warnings only — out-of-scope stamped entries, or honest skip lines under `--apply` (stamp re-read on TOCTOU / rename refusal); `3` = a hollow owning carrier — an owning-face carrier detected WITHOUT a skills payload — refuses its surfaces at PLAN time, those surfaces plan no moves; repair it via the owning-channel command named in the report (e.g. `plugin-sync install` for the zcode cache) and re-run; precedence over `1`/`2`.

```bash
# Preview the plan — zero mutations
vesma doctor heal

# Execute the plan
vesma doctor heal --apply

# CI: machine-readable plan/outcome
vesma doctor heal --json

# Alternate home (cross-environments)
vesma doctor heal --home /path/to/alt-home
```

---

## `health`

Functional health probes over Vesma's surfaces — does the product's functionality actually WORK right now: memory write/search roundtrip, CCR compress/retrieve, the assemble/usage loop, code-graph status, recall recency, service transport, hooks wiring. The contrast to keep in mind: [`doctor`](#doctor) answers "is the INSTALLATION intact"; `vesma health check` answers "does the product's functionality actually work".

```text
vesma health [OPTIONS]          # the same pass as `vesma health check`
vesma health check [OPTIONS]
vesma health trends [OPTIONS]
```

| Option (`check`) | Default | Description |
|--------|---------|-------------|
| `--json` | `false` | Emit the pinned `vesma.health.v1` JSON object instead of the text table (pure payload on stdout; notices on stderr). |
| `--probe ID` | all | Run only these registry probes (repeatable; registry order preserved). An unknown id is a usage error (exit 2), never a silently-dropped probe. |
| `--deep` | `false` | Enable the heavier optional probe variants (larger synthetic payloads, wider search windows). |
| `--store/--no-store` | `--store` | Persist this run into the metrics history store (the same metrics sidecar; master switch: `health_check.store_history`); `--no-store` skips the write for this run only. |
| `--snapshot` | `false` | Write ONE bounded memory card summarizing this run (config default: `health_check.snapshot_to_memory`). |
| `-c, --config PATH` | — | Path to config.yaml. |

| Option (`trends`) | Default | Description |
|--------|---------|-------------|
| `--out PATH` | stdout | Write the self-contained offline HTML trend report (inline CSS/SVG sparklines, status strip, data table; renders with zero network) to PATH instead of the text table. |
| `--last N` | `100` | Render the N most recent probe rows (newest first; clamped to the store's 1..1000 window). |
| `-c, --config PATH` | — | Path to config.yaml. |

Exit codes (`check`): `0` = no FAIL (WARN/SKIP allowed), `1` = one or more probes FAILed, `2` = config/usage error (disabled surface, unknown `--probe` id, invalid config). Exit codes (`trends`): `0` = history rendered or honestly empty, `2` = config/usage error.

Probes: `store_roundtrip` (memory: write a nonce-tagged probe row, find it by search, delete it), `compress_retrieve` (CCR: compress synthetic text, retrieve the original back with its marker metadata, verify the strict negatives — bogus hash, wrong-issuer validation, hash-only refusal under strict), `assemble_usage` (a `metrics_id` is issued and an empty-touched `usage_report` is accepted), `graph_status` (read-only registered-graphs status — never a reindex), `recall_recency` (records the top hit's age; warns on a staleness inversion; never FAILs), `transport` (local service reachability; SKIP when no supervisor is running), `hooks_wiring` (informational). A surface that is not configured in this installation SKIPs; FAIL means configured but broken.

> Runs with history on land per-probe rows into the same metrics sidecar the vitals plane uses; `vesma health trends --out health.html` renders the accumulated picture. `trends` only reads — it never runs probes and is not gated by `health_check.enabled`.

### Examples

```bash
vesma health check                                # full pass, text report
vesma health check --json                         # scripted pass, pinned schema
vesma health check --probe compress_retrieve --probe graph_status
vesma health check --snapshot                     # + one memory summary card
vesma health trends --out health.html --last 200  # offline HTML over the history
```

Config knobs (`config.yaml`):

```yaml
health_check:
  enabled: true            # false = the whole surface refuses with exit 2
  store_history: true      # persist runs into the metrics sidecar
  snapshot_to_memory: false
  snapshot_project: vesma
  timeout_s: 10.0
  probes:
    transport: false       # per-probe toggle; unknown ids fail config load loudly
```

---

## `metrics`

Money metrics over the turn-usage plane (nhi-15) — read-only over every store it reads. (The HTTP dashboard endpoints are a different surface: [metrics.md](metrics.md).)

### `metrics baseline`

Money baseline over the last `--days`: medians/p90 tokens per turn and per session, USD/day priced through the versioned tariff table, the session-type breakdown and the cached-input share. Source: the sidecar's own `turn_usage` plane, or an explicit harness ledger via `--from-harness` (STRICTLY READ-ONLY — the baseline never mutates a store it reads). An empty plane is a loud NO-DATA (`n/a`), never a zero; unknown models are FLAGGED in the table, never priced. Every run writes a JSON snapshot under `<data_dir>/baselines/`; `--by-harness` adds the cross-harness cut (always present in the JSON snapshot).

```text
vesma metrics baseline [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--days / -d` | `7` | Window length in days (1–400), ending now (UTC). |
| `--from-harness` | — | Read turns from a harness ledger (e.g. a ZCode `db.sqlite`) — strictly read-only. |
| `--no-snapshot` | `false` | Do not write the JSON snapshot. |
| `--by-harness` | `false` | Print the per-harness_id cut: USD/day + per-turn medians. |
| `--config / -c` | — | Path to `config.yaml`. |

Exit codes: `0` report printed · `1` baseline source unavailable · `2` `--days` outside 1–400 (parameter error).

### `metrics session-type`

The operator's manual classification axis: label a session `task` / `chat` / `background`, or clear a label with `unclassified`. Writes the born-final `session_labels` table of the metrics sidecar; `--list` prints the current labels. The baseline groups unlabeled sessions under `unclassified`.

```text
vesma metrics session-type SESSION task|chat|background
vesma metrics session-type --list
```

Exit codes: `0` labeled / cleared / listed · `1` no metrics sidecar (start the server once first) or a sidecar write failure · `2` missing arguments or an unknown session type.

### Example

```bash
vesma metrics baseline --days 30 --by-harness
vesma metrics session-type sess_abc123 task
vesma metrics session-type --list
```

---

## `ledger`

Session Context Ledger operator surface (VESMA-R14.1): per-session status, byte-verify, cascade purge, lifecycle closure and the per-project opt-out. No command ever displays row content — counters and ids only. All subcommands take `--config` (no short form on this group).

### `ledger status`

Global ledger counters (rows / bytes / redactions, `max_total_bytes`, `ttl_days`) plus serving and TTL panels, then a per-session rollup (rows, bytes, seq span). `--project` / `--session` narrow the rollup.

```text
vesma ledger status [--project SLUG] [--session ID]
```

### `ledger verify SESSION --project PROJECT`

Byte-verify one session's rows: recomputes every row's SHA-256 over the bytes at rest and compares against the minted `content_hash` — the zero-loss check the compact flow relies on. `--project` is required.

```text
vesma ledger verify SESSION --project PROJECT
```

### `ledger purge SESSION --project PROJECT [--force]`

Cascade-purge one session: memory rows, their chunk vectors, FTS entries and counters — a journal row without content. Destructive by nature: the typed session-id confirmation is required unless `--force`.

```text
vesma ledger purge SESSION --project PROJECT [--force]
```

### `ledger close SESSION --project PROJECT --agent AGENT [--note TEXT]`

Lifecycle closure (R14.4): flushes the `close` role and runs the closure rotation — the chain is sealed (`closed_at` on every session row), the serving cursor is retired, active pointers are rotated. The closed session stops being a live serving target while its data stays intact; purge and TTL cleanup are separate surfaces, and closing deletes nothing. Identity-bound: `--agent` must match the session's binding — the first closer of an unbound session becomes its binder, and a foreign agent closing a bound session is refused with the session left untouched. `--note` defaults to `"Session closed."`.

```text
vesma ledger close SESSION --project PROJECT --agent AGENT [--note TEXT]
```

### `ledger disable --project PROJECT` / `ledger enable --project PROJECT`

The per-project opt-out plane: `disable` makes flushes refuse and silences the session-lane for that project; `enable` clears it. The global knob `vesma.session_ledger.enabled` stays authoritative in both directions.

```text
vesma ledger disable --project PROJECT
vesma ledger enable --project PROJECT
```

Exit codes: `0` success · `1` missing `--project` / `--agent`, a confirmation mismatch, a verify mismatch (rows named), or a forbidden close.

### Example

```bash
vesma ledger status
vesma ledger verify sess_abc123 --project vesma
vesma ledger close sess_abc123 --project vesma --agent codey --note "wave done"
```

---

## `integration memory`

The memory-switch status report (ADR-0034, MS-0) under its canonical home since CLI topology v2 — the harness layer belongs to the `integration` domain. Read-only per-harness memory-attachment report: never writes, never touches the network; MCP configs are read to enumerate server KEYS only (never env values or command lines), and store markers are reported as existence + mtime. The diagnostic for "which memory engine is my agent actually on?".

```text
vesma integration memory [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--target / -t <name>` | all detected | Narrow to specific harness(es); repeatable. |
| `--home <dir>` | `~` | Inspect an alternate home directory. |

Per harness the table shows: pack attachment (stamps: attached / stale / missing counts), MCP registration (whether the `vesma` server entry is present, plus any external memory engines seen in the harness config), the built-in store markers (`data`, `vault`, `data/vesma.db` — existence + mtime) and the active precedence mode (`overlay+mirror`; `replace`/`off` arrive with MS-1).

The former top-level spelling `vesma memory status` remains as a hidden deprecated alias — identical behavior plus a one-line `[deprecated]` hint on stderr (see [Hidden deprecated aliases](#hidden-deprecated-aliases-cli-topology-v2)).

### Example

```bash
vesma integration memory
# ┌─────────┬──────────────┬─────────┬─────────────────┬─────────────┬───────────────┐
# │ Harness │ Pack         │ MCP     │ External engines │ Vesma store │ Precedence    │
# │ zcode   │ attached (25)│ vesma ✓ │ obsidian-mcp     │ db ✓ 10:01  │ overlay+mirror│
```

Exit codes: `0` when the report was produced (it is a status surface, not a health gate — `doctor` and `integration verify` govern health).

---

## Component commands

The component surface of the USER profile — registry verbs on `vesma service components`, lifecycle control on [`vesma service`](#service) itself. One unified surface for every component: the built-in bundle (`board`, `metrics`) and operator-authored external ones alike. A component is any valid manifest in `~/.config/vesma/components.d/`. The release bundle owns `board.yaml` / `metrics.yaml`; **anything else in that directory is operator-authored and never rewritten by the engine** — `vesma service components update` on such a file is refused with "managed by operator, edit the file".

The pre-topology-v2 top-level spellings (`vesma install` / `status` / `start` / `stop` / `restart` / `update` / `configs`) remain as hidden deprecated aliases of the verbs below — identical behavior plus a one-line `[deprecated]` hint on stderr; removal not before 9.0 (see [Hidden deprecated aliases](#hidden-deprecated-aliases-cli-topology-v2)).

Semantics shared by the whole family:

| Rule | Behavior |
|------|----------|
| `NAME` xor `--all` | Specify one or the other — both together is a refusal (exit 1) |
| Bare calls never bulk-mutate | `start` / `stop` / `restart` / `update` without a target refuse loudly with the component list and the `--all` hint; bare `components install` lists what is installable and changes nothing (exit 0); bare `service logs` reads the consolidated sources (ADR-0054 — read-only, exit 0; an unknown `--source` is the usage error, exit 2) |
| Exit codes | `0` success (informational listings included) · `1` refusal (unknown component, missing target, supervisor unreachable) · `2` usage error |
| Offline registry | `components status` / `components configs` read disk state and answer with the supervisor down; the live column says "unknown" explicitly instead of failing |

### `service components install`

```text
vesma service components install NAME
vesma service components install --all
vesma service components install            # informational: the installable set, changes nothing (exit 0)
```

| Argument / Option | Description |
|-------------------|-------------|
| `NAME` | Per-component manifest install. A bundled component is (re)written from this release's bundle (a diverging installed manifest is preserved as a one-time `.pre-regen.bak` backup); an operator-authored manifest is validated fail-closed and left untouched. Data dirs and config schemas are materialized. Idempotent. |
| `--all` | The full installation: manifests, per-component venvs and the systemd user unit — identical to [`vesma service install`](#service). |

### `service components status`

```text
vesma service components status [NAME] [--json] [--socket PATH]
```

The registry table: Component · Origin (`bundled` / `operator`) · Version · State. The registry half is disk-state and works with the supervisor down; the live state (`running` / `stopped` / `failed` + pid) comes from the supervisor over its control socket and reads `unknown` when it does not answer (with an explicit note).

`--json` emits the same data machine-readably — the supervisor reachability travels INSIDE the payload (`supervisor.reachable`, with `reason` when false), so pipes never parse prose.

### Runtime lifecycle: `service start` / `stop` / `restart`

```text
vesma service start NAME | --all
vesma service stop NAME | --all [--force]
vesma service restart NAME | --all
```

The same control-plane dispatch [`vesma service start` / `stop` / `restart`](#service) use (details in the `service` section): `start` and `stop` are idempotent (an already-running / already-stopped component is reported as-is); `restart` is a real stop-then-start cycle and NOT idempotent — a retry after a lost response performs a second restart. `--all` walks every installed component in topological order (`stop --all` in reverse); a bare call refuses — never a bulk mutation.

### `service components update`

```text
vesma service components update NAME
vesma service components update --all
```

Regenerates a component's manifest from this release's bundle. With NAME: a **bundled** component's manifest is rewritten when its bytes differ from the shipped bundle (the previous bytes are kept as a one-time `.pre-regen.bak` backup) — after a regeneration, restart `vesma.service`; an **operator-authored** manifest is REFUSED ("managed by operator"). With `--all`: every stale bundled manifest at once. Bare invocation refuses — it is never a bulk mutation.

Two contract details worth knowing:

- Targets are resolved **by file stem**, not through the fail-closed registry — a stale (schema-invalid) bundled manifest is exactly what `update` exists to heal.
- The application self-update family lives on [`vesma self-update`](#self-update) (the top-level `update` spelling additionally carries the legacy self-update FLAG forms as hidden aliases so installed units and scripts keep running). A legacy flag TOGETHER with a component NAME is refused loudly — the flag belongs to the self-update family and must never silently swallow the NAME.

### `service components configs`

```text
vesma service components configs [NAME] [--json]
```

Bare: the per-component table Manifest · Env file · Data dir. With NAME: the effective config path the component receives plus its key config fields — origin, manifest, config path, env file, data dir, runtime dir, venv bin, config schema. `--json` emits the same machine-readably. Writing configs is out of scope — edit the manifest or the config file directly.

---

## `self-update`

> **Canonical name since the component UX (6.2.0).** The application self-update family lives under `vesma self-update` — the component-manifest verb lives under [`vesma service components update`](#component-commands) (the former top-level `update` spelling is its hidden deprecated alias). The legacy FLAG forms (`vesma update --yes`, `--check`, …) keep working as hidden aliases on both surfaces so scripts and the shipped systemd unit (`vesma update --yes --scope=user`) keep running; the legacy SUBCOMMAND spellings are gone — `vesma update check` would now read `check` as a component name and refuse.

**`vesma self-update` is the single door for updating an installation.** One
run inventories every part it finds on the machine — the user CLI (the pip
copy this vesma runs from), the integration pack, the zcode hooks wrapper, the
system profile (`vesma system update`) and the `vesma.service` unit — asks
PyPI for the latest release, prints a **plan before anything changes**, asks
for confirmation, applies, runs health gates and **rolls back automatically**
when a gate degrades.

```text
vesma self-update [--yes] [--dry-run] [--scope user|all] [--verbose]
vesma self-update rollback [--yes] [--dry-run] [--verbose]
vesma self-update check
vesma self-update apply [OPTIONS]
vesma self-update timer install|uninstall|status
vesma self-update components [--json]
```

### The one command

| Flag | Meaning |
|------|---------|
| (none) | In a terminal: the plan, then `Apply the plan? [y/N]`. Without a terminal (pipes, CI): the plan only, exit 0, nothing is changed. |
| `--yes`, `-y` | Apply without the prompt — the form scripts, CI and the shipped timer unit run. |
| `--dry-run` | Print the plan and stop: no prompt, no snapshot, no pip, no sudo, no service restart. Two dry-runs on the same machine print the same bytes. |
| `--scope user` | Only what your user owns: the user CLI, the integration pack, the hooks wrapper. **Never elevates** — not even `sudo -n true`. |
| `--scope all` | The default. Also updates the system profile and restarts `vesma.service`, through `sudo -n`. |
| `--verbose` | The full pip output instead of a one-line summary (on failure the last pip lines are shown either way). |

The plan is plain text with fixed columns: it does not depend on the terminal
width and carries no timestamps. It shows every part's current version, target
version and action, the health of the service before the update, the exact
elevated commands, an excerpt of the CHANGELOG between the two versions and
the steps in the order they run. When there is nothing to update, the plan is
three lines.

The steps run in this order: the user CLI, the integration pack, the hooks
wrapper, the system profile, the service restart, then the gates. As soon as
the user CLI's version on disk differs from the running one, the remaining
steps continue in a **child process of the new binary** — a process never
works on a mix of old and new code.

Exit codes:

| Code | Meaning |
|------|---------|
| `0` | Everything is up to date, or the plan was applied and every required gate is green. Also: the plan was only printed (no `--yes` and no terminal; `--dry-run`). |
| `1` | Refused **before any change** — nothing was touched. Examples: elevation is not available for the system leg (the message names `--scope user`), a foreign environment, no answer from PyPI, a corrupted snapshot, or the pip run of the user CLI failed. |
| `2` | Applied, then **rolled back automatically** — a step failed after the first change, or a health gate that was green before the update went red after it. The installation is back on the previous version; the report names the reason. |
| `3` | **ROLLBACK INCOMPLETE** — a mixed state that needs attention. The report prints the table "leg: where it stands" and the exact manual commands. |

A malformed command line (an unknown flag, a `--scope` value outside
`user|all`) is a usage error and exits `2`, as everywhere else in the CLI —
stderr then shows `Usage:` and nothing ran. It is not a rollback.

### Health gates and the automatic rollback

After the last step the run checks that the user CLI reports the new version,
the integration pack is current (0 stale, 0 missing), the hooks wrapper equals
the packaged scripts byte for byte, the system profile reports the new
version, `vesma.service` is active and `GET http://127.0.0.1:8787/health`
answers 200 three times in a row. A gate that was **already red before the
update** never triggers a rollback — it is printed as `PRE-EXISTING` in the
plan and in the report.

When a gate degrades, the run rolls back by itself: the user CLI is pinned
back, the integration pack and the wrapper return to the previous version,
the system profile is rebuilt from the old binary, the service restarts, and
the gates must be green at the previous versions. Exit code `2`. When a part
cannot come back, the run stops with exit code `3` and prints the commands to
run by hand.

### The snapshot and `rollback`

Right before the first change the run writes one file,
`~/.local/share/vesma/self-update/snapshot.json` (directory `0700`, file
`0600`): the version of every part before and after the update, the steps and
the reason of a failure. It holds no secrets and is kept after a successful
update until the next plan is confirmed. A corrupted snapshot, or one that
belongs to another installation, is refused without any change.

`vesma self-update rollback` returns the installation to the state before the
last update, from that snapshot. It prints the rollback plan (current and
previous state of every part), asks for confirmation (`--yes` skips it,
`--dry-run` prints the plan only), runs the steps in the update's order and
checks the gates at the previous versions. Exit code `0` — rolled back; `1` —
refused (no snapshot, already rolled back, or a part stands on a version that
is neither the old nor the new one: move it by hand first); `3` — rollback
incomplete. An interrupted update or rollback resumes on the next
`vesma self-update` or `vesma self-update rollback` without asking again.

**Honest limitation.** The system profile keeps no copy of its previous
revision — `vesma system update` always materializes the version of the
binary that runs it. Rolling the system profile back therefore
**re-materializes it from PyPI: the rollback of an update that touched it
needs the network.** If the profile stood on a revision of its own before the
update, it returns to the user CLI's previous version, not to that revision —
the rollback plan says so.

A second run started while one is in progress is refused by a lock and
changes nothing.

### What the system leg executes

The system-profile and service legs run `sudo -n <console-script> vesma
system update` — and that console script lives in **your user venv**, so
root executes code from a user-writable tree. This is the same trust
boundary as the manual ritual that preceded the one command (on a machine
where `sudo` works non-interactively you already hold root; the
materialization itself runs as root over pinned requirements), stated here
so it is a written contract, not a surprise. Vesma targets single-user
machines; on a shared host the hardening option is a root-owned staging
copy of the target version (a possible future change, card f2ba397e).

### Subcommands

| Subcommand | Description |
|------------|-------------|
| (bare) | The one command: plan, confirmation, apply, gates, automatic rollback. Flags as above. |
| `rollback` | Back to the state before the last update — see above. |
| `check` | Report every update surface only — never applies, never prompts. Safe in pipes and CI. |
| `apply` | **Low-level primitive**: the user CLI alone — the pip copy this vesma owns plus the global npm package, best-effort. No plan, no snapshot, no gates, no rollback. Never prompts (invoking `apply` IS the confirmation); `-y/--yes` is accepted as a no-op. `--to <version>` pins a version — a downgrade works; `--scope` — only `user` exists; `--verbose` prints the full pip output. |
| `timer install` | Install and enable the weekly systemd user timer (`Persistent=true`). Inside a distrobox/container this REFUSES with exit 1 by default — units installed there would be dead (#468). Run it on the host, or pass `--force` for the intentional box-aware install (units land in the HOST home, one ExecStart line per box). |
| `timer uninstall` | Disable and remove the timer; from a box it removes only this box's ExecStart line from the HOST units. |
| `timer status` | Unit presence, enabled state and last trigger (`--json` for scripting); inside a box it also reports the HOST units and names the box. |
| `components` | The component inventory (below) — local state only, no network. |

The weekly timer runs `vesma self-update --yes --scope=user`: it applies the
plan without a prompt and never elevates — the system profile and the service
stay with the operator.

The deprecated flag aliases keep their old behaviour and never enter the
one-command flow (each prints a one-line `[deprecated]` hint naming the
canonical `vesma self-update …` spelling on stderr; stdout stays clean):
`--check` → `check`; `--to`/`--scope` → `apply --to`/`apply --scope`;
`--install-timer`/`--uninstall-timer` → `timer install`/`timer uninstall`.
`--dry-run` cannot be combined with them. Options placed before the
subcommand word are ignored with an explicit stderr note.

The `check` report is cached for 24h; if the installed version is newer than the cached `latest` (right after a self-upgrade), the cache is re-checked once synchronously. When the installed version is still newer than everything published, the report says `newer than published latest (local build?)`.

### The pip alias family row

`vesma` and `vesma-memory-server` are canonical PyPI names of the SAME codebase (`mnemos-memory-server` is the deprecated legacy mirror — noted here, not in the table). The `check` report collapses the aliases into ONE row, `pip: vesma (family)`: Installed = the detected dist and version, Latest = the family max over the aliases' published versions (fetched per alias, cached in the shared `update-check.json`), and the Note names the alias actually installed — e.g. `up to date (installed as vesma-memory-server — same codebase, alias package)`. With nothing installed the row reads `not installed — pip install --user vesma`.

### Component inventory

`vesma self-update components` shows what is installed and how each piece updates — every row is read from local state (files, sqlite, `systemctl --user`, `npm ls`), never from the network. Honest `-` where a component is absent or its version is not cheaply readable.

| Component | Installed | Update path |
|-----------|-----------|-------------|
| pip dist | `<dist> <version>` (first of `vesma-memory-server` / `vesma` found) | `vesma self-update` (low-level: `apply`) |
| integration pack | pack version + aggregate stale/missing across detected targets | `vesma self-update` (alone: `vesma integration update`; `setup` when files are missing) |
| cortex bundle | `vesma-cortex-v1` name + weights revision from the shipped manifest | ships with the wheel |
| embedder | model id + fingerprint (vector-store vintage when readable; `VINTAGE MISMATCH` on a stale index) | `vesma reindex` after a model switch |
| npm package `@vesmaro/vesma` | global version or `-` | `vesma self-update apply` (npm leg, best-effort — not part of the one command) |
| update timer | enabled / installed (disabled) / not installed — plus the box note | `vesma self-update timer install` |
| prod venvs | comma-separated venv names, ONE row | MANUAL GATE — upgrade runbook |
| go binaries | comma-separated names, report only | goreleaser releases (checksums) |

### Example

```bash
# The whole installation: plan, confirmation, apply, health gates, automatic rollback
vesma self-update

# See the plan without changing anything (the same bytes every time)
vesma self-update --dry-run

# Apply without a prompt; only what your user owns — never elevates
vesma self-update --yes --scope=user

# Apply without a prompt, including the system profile and the service
vesma self-update --yes

# Back to the state before the last update
vesma self-update rollback

# Report every update surface only — canonical spelling of the old `--check`
vesma self-update check

# The low-level primitive: the user CLI alone, pinned to a version (a downgrade works)
vesma self-update apply --to 5.1.1

# Weekly auto-update of what your user owns (run ON THE HOST — #468)
vesma self-update timer install

# What is installed, and what updates it
vesma self-update components
```

Restart running clients (MCP / `serve`) after a successful update to pick up
the new version; `vesma.service` is restarted by the run itself whenever the
system profile moved.

---

## `config`

Inspect and validate the **USER profile's** config — read-only, never a write verb (edit the file directly with your editor of choice; the SYSTEM conffile is a different domain: [`vesma system config`](#system)). This domain never switches targets by euid/env — two explicit verbs, no auto-detect.

```text
vesma config show [--json]
vesma config validate
vesma config paths [--json]
```

| Subcommand | Purpose |
|------------|---------|
| `show` | The resolved USER config path + the effective settings (env overrides included). An absent config file is an honest note + exit 0 (zero-config baseline). |
| `validate` | Parse + schema-validate the resolved config — the SAME `load_settings` check [`doctor`](#doctor) runs; one-line verdict, exit 0/1. |
| `paths` | The USER profile's paths — the SAME table `doctor paths` renders. |

The resolved config file follows the doctor's search order: `$VESMA_CONFIG` → `./config.yaml` → `~/.vesma/config.yaml`. `--json` (show / paths) emits the same data machine-readably.

---

## `system`

The SYSTEM profile's domain — apt vs systemctl: `vesma system` installs, updates and uninstalls the system profile (the FHS tree: `/etc/vesma`, `/var/lib/vesma`, `/usr/lib/vesma`); [`vesma service`](#service) drives the daemon's runtime and the user-profile install; the user's config is the [`vesma config`](#config) domain. The lifecycle verbs require root (`sudo`) and delegate to the same machinery as the former `vesma service <verb> --system` spellings, which remain as hidden deprecated aliases (a `[deprecated]` hint on stderr; removal not before 9.0).

```text
vesma system install
vesma system update
vesma system uninstall [--yes] [--dry-run]
vesma system doctor
vesma system config show|validate|paths|set --file PATH
```

| Verb | Purpose |
|------|---------|
| `install` | Install the SYSTEM profile: the FHS tree, the `vesma` service account, root-owned venv revisions, the systemd system unit, install-state. |
| `update` | Update the SYSTEM profile in place: materialize the running build's revisions beside the current ones, atomic symlink swap, health gate, rollback on failure; drift refuses loudly BEFORE any action; re-runs are idempotent. |
| `uninstall` | Uninstall the SYSTEM profile: the exact inverse of the install-state (recorded artifacts only, removed in reverse creation order; `/var/lib/vesma` data is preserved; state ↔ filesystem drift refuses loudly without touching the tree). |
| `doctor` | The SAME health pass as the L1 [`vesma doctor`](#doctor) — additionally registered here; checks BOTH profiles; under root names the roots it is diagnosing (G2). The L1 spelling stays primary. |
| `config` | The SYSTEM conffile sub-domain (`/etc/vesma/config.yaml` through the FHS manifest resolver — never a user path); see below. |

```bash
# On a server (root):
sudo vesma system install    # lay down the FHS profile
sudo vesma system update     # roll out a new build with a health gate
sudo vesma system uninstall --dry-run   # preview the validated removal plan
sudo vesma system uninstall --yes       # execute (scripts; interactive prompt otherwise)
```

The whole profile is one unit — there are no per-component or `--all` forms here (that is the user-profile `vesma service uninstall`). `uninstall` carries a typed confirmation: an interactive prompt in a terminal, `--yes` for scripts/automation, `--dry-run` to print the validated plan as `dry-run:` lines without touching anything (no systemctl calls, no unlinks); a non-interactive stdin without `--yes` aborts with exit 1 — an unattended pipe must never silently uninstall the system profile.

### `system config` — the conffile sub-domain

Target is `/etc/vesma/config.yaml` resolved through the FHS manifest — never a user path. `show` / `validate` / `paths` are read-only and work unprivileged EXCEPT where the `0640 root:vesma` mode blocks reading: then the command says so loudly with the sudo hint and exits 1 (it never escalates itself and never falls back to user paths — the USER config is the `vesma config` domain).

| Subcommand | Purpose |
|------------|---------|
| `show` (`--json`) | The SYSTEM conffile path + its effective settings (root tree). Absent conffile = zero-config baseline, honest note, exit 0. |
| `validate` | Parse + schema-validate the SYSTEM conffile (the same `load_settings` validation the doctor runs, pointed at the FHS path only). Absent conffile is valid; invalid exits 1. |
| `paths` (`--json`) | The SYSTEM profile's paths — every row from the FHS manifest resolver (config root, conffile, components.d, env.d, data root, install state, unit, cache, static). Path math only — readable without root: seeing where the system profile lives must not require the privileges of changing it. |
| `set --file PATH` | Install a validated config as the SYSTEM conffile — the ONLY write. |

The `set --file` discipline:

- **Validate-first**: the candidate goes through the SAME `load_settings` validation; an invalid candidate is refused with the tree untouched (no backup, no replace) — exactly the bytes you wrote are what gets validated, then installed.
- **Backup**: the current conffile is backed up same-dir (`.bak-<ts>`), atomically, manifest-owned.
- **Atomic install**: same-dir tmp + rename, with mode/owner per the FHS manifest (`0640 root:vesma`).
- **Gates**: requires root; refuses when the system profile is not installed (the install-state IS the gate — a hand-created `/etc/vesma` without a system install is refused).
- **No editor from root (G3)**: the manual path is `sudoedit /etc/vesma/config.yaml`.
- The report names from/to/backup plus the restart note — the daemon reads the config once at startup, so restart the service after a `set`.

---

## `service`

Installing the Vesma service (USER profile) and driving the supervisor (service-lifecycle v1). Installer verbs prepare files and the unit; client verbs (`status` / `health` / `start` / `stop` / `restart` / `logs`) talk to the running supervisor over its control socket (every client verb accepts `--socket` to point at a non-default control socket — tests, multi-instance machines). The component registry verbs live on [`vesma service components`](#component-commands). The SYSTEM profile lives on [`vesma system`](#system); the former `--system` flag forms on `install` / `uninstall` / `update` are hidden deprecated aliases of the `vesma system` verbs (identical behavior + a `[deprecated]` hint on stderr; removal not before 9.0), and `vesma service update` exists only as that deprecated alias surface — bare it refuses, pointing at `vesma system update` (the user profile updates via `vesma self-update`).

```text
vesma service install
vesma service uninstall [name] [--all]
vesma service status [component] [--socket PATH]
vesma service status --all [--deep]
vesma service health [component] [--socket PATH]
vesma service start {component} | --all [--socket PATH]
vesma service stop {component} | --all [--force] [--socket PATH]
vesma service restart {component} | --all [--socket PATH]
vesma service logs {component} | [--source core|journal|hooks|all] [--since DATE] [--follow] [--tail N] [--socket PATH]
vesma service run [--socket PATH] [--config PATH]
```

| Verb | Purpose |
|------|---------|
| `install` | Install the service (USER profile): component manifests, data dirs, venvs, the systemd user unit. |
| `uninstall [name]` | Remove one component; with `--all`, the whole installation. |
| `status [component]` | Live component state (or one component) as JSON. With `--all`, machine-wide instance discovery instead (see the client verbs below). |
| `health [component]` | Global and per-component health — the supervisor's own verdict. |
| `start {component} \| --all` | Start a component (idempotent) — or every installed one in dependency order (topo). |
| `stop {component} \| --all` | Stop (idempotent), `--force` is the hard kill — `--all` in REVERSE dependency order. |
| `restart {component} \| --all` | Restart (NOT idempotent by contract) — `--all` in dependency order. |
| `logs` | Component ring buffer via NAME; without NAME — the consolidated sources `--source core\|journal\|hooks\|all` (default all: timestamp merge, source tags; every line masked; empty output names the sources). Full guide: [logging.md](logging.md). |
| `run` | Run the service in the foreground: supervisor + control socket + in-process core (console muted when stderr is not a TTY — the core log lives in the file). |

### `service install`

Idempotent — re-running regenerates every artifact; hand edits to the unit are overwritten by design (the "manual unit edit" threat model). Inside a container the filesystem hardening directives are loudly downgraded: a marker in the unit plus report lines.

### `service uninstall`

Removes only files the install flow owns (manifest, env file, venv). Component data dirs are operator data and are preserved. `--all` stops and disables the unit, removes it and all components.

### Client verbs: `status` / `health` / `start` / `stop` / `restart` / `logs`

All client verbs require a running supervisor (`vesma service run`); with a silent control socket they exit 1 with a hint. `--socket <path>` overrides the socket (tests, multi-instance machines).

- `status` prints the live state (running / stopped / failed plus PID and uptime where available) as JSON for every installed component — or only the one named as the argument. `--all` switches to machine-wide INSTANCE discovery (ADR-0058 §6) and needs no supervisor: three layers — instance-registry claims → `vesma*` systemd unit scan (user and system scopes) → hello-probe of each claimed endpoint — with explicit discrepancy lines between the layers. `--deep` (only with `--all`) additionally probes the config-declared default ports (api, mesh.tcp, mcp.front) for live holders outside the registry; a port scan beyond the claimed/config-declared ports is never done. The `--all` output carries no secrets (ids, ports, paths, unit names only); combining `--all` with a component name or `--socket` is a usage refusal — different discovery planes.
- `health` is the supervisor's own verdict (healthz semantics): `OK` when the component process answers its readiness probe; `DEGRADED` / `FAIL` with the reason otherwise. Run it after `start` / `restart` to confirm the component actually came up.
- `start` launches the component from its installed manifest. An already-running component is reported as-is instead of failing — start scripts can invoke it unconditionally. Bare invocation refuses (never a bulk mutation); `--all` starts in dependency order (`depends_on` before dependents). Confirm readiness with `vesma service health`.
- `stop` stops gracefully first (SIGTERM, short grace period); `--force` skips the graceful phase and SIGKILLs after a short delay — for a wedged process only, since in-flight work is lost. An already-stopped component is reported as-is. `--all` stops in REVERSE dependency order (dependents torn down before what they depend on).
- `restart` is a real stop-then-start cycle, not a no-op: unlike `start`/`stop` it is NOT idempotent — a retry after a lost response performs a second restart. Use it to reload a component after a config or manifest change. `--all` restarts in dependency order.
- `logs` prints the last `--tail` lines (default 100, cap 10000) from the component's log source, or keeps streaming new lines with `--follow` / `-f` until the component stops. Log lines are OPERATOR DATA rendered through plain `Text()` — never through rich markup (a child emitting markup must not style the trusted CLI) — and an EMPTY result says so explicitly with the source named: silence is never an answer. The former top-level `vesma logs NAME` habit answers with a loud stderr redirect here.

### `service run`

Run the service in the foreground: supervisor + control socket + in-process core. The memory-server core (the same app `vesma serve` runs) is embedded IN THIS PROCESS as the supervisor's own heart (service-lifecycle v1 §3.1): death of the core = death of the supervisor (fail-fast, exit 1, the systemd unit restarts — there is deliberately no core-restart mechanism). Board and children come from their manifests. Single-instance mode: when a live supervisor already answers on the socket, the command exits 0 with a message.

| Option | Default | Description |
|--------|---------|-------------|
| `--socket` | socket default | Control socket override (tests). |
| `--config / -c` | — | Path to `config.yaml` (bind/port of the core API). |

```bash
# Install (on the host — a systemd user unit)
vesma service install

# Run the service; the supervisor owns the state
vesma service run

# From another session: state, health, control
vesma service status
vesma service health
vesma service start board
vesma service logs board --follow
vesma service stop board
```

Installation diagnostics — `vesma doctor service` (read-only, DR-01…DR-30).

---

## `logs`

> **Canonical home since CLI topology v2.** The top-level `logs` name belongs to the PIPELINE-TRACE viewer (its former `task-logs` spelling remains as a hidden deprecated alias with a `[deprecated]` stderr hint); component (supervisor) logs live on [`vesma service logs NAME`](#service). The old habit `vesma logs NAME` — a positional that used to mean component logs — still prints the trace view plus a loud stderr redirect naming `vesma service logs NAME` (no silent substitution; a non-component positional stays a usage error exactly as before).

View pipeline traces (M6 explainability layer) — a compact table over the append-only `traces` table the knowledge pipeline writes per task: what ran, on which memories, with what outcome.

```text
vesma logs [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--task / -t` | — | Filter by task label (free string; known: `cluster`, `synthesize`, `publish`, `recall`, `tags_add`, `tags_remove`, `tags_rename`). |
| `--project / -p` | — | Filter by project slug. |
| `--limit / -l` | `50` | Maximum number of traces to show. |
| `--since` | — | Only traces after this ISO date (e.g. `2026-06-01`). |
| `--follow / -f` | `false` | Poll every 2 s and print new rows (`tail -f` style). Stop with `Ctrl+C`. |
| `--config / -c` | — | Path to `config.yaml`. |

### Example

```bash
vesma logs --task cluster --project vesma --limit 20

# Watch the pipeline live
vesma logs --follow

# The old component habit: traces still print + a redirect to service logs
vesma logs board
# [deprecated] component logs moved — use: `vesma service logs board` (stderr)
```

### Related

- HTTP equivalent: [`GET /traces`](http-api.md#get-traces--list-pipeline-traces)

---

## `scanner`

Background secrets scanner — Layer 2 of the federation defence-in-depth. The scanner periodically re-scans the corpus for secrets missed at write time and auto-tags hits `mnemos:no-federate` so they are excluded from all external exchange. These subcommands are the manual trigger and status view.

### `scanner run`

Run one scanner pass synchronously and print the summary.

| Option | Default | Description |
|--------|---------|-------------|
| `--full` | `false` | Force a full corpus scan (ignore the incremental boundary). Default is incremental: only records modified since the last successful scan. |
| `--config / -c` | — | Path to `config.yaml`. |

The summary reports `records_scanned`, `records_tagged`, `records_skipped`, `duration_sec`, matched pattern names with counts (never raw values), and the timestamp.

### `scanner status`

Print the scanner's current state — enabled, running, configured interval and incremental mode, last scan timestamp, cumulative records tagged, next scheduled run.

### Example

```bash
vesma scanner run --full
# ✓ Scan complete (full)
#   records_scanned: 142
#   records_tagged:   0
#   records_skipped:  2
#   duration_sec:     1.83
#   patterns_matched: (none)
#   timestamp:        2026-09-05T12:00:00+00:00
```

### Related

- [sync.md](sync.md#mnemosno-federate-exclusion) — what `mnemos:no-federate` excludes

---

## `graph`

Project-graph registration lifecycle: register a project root on disk so the code-graph tools can index and search it, re-point a ghost registration when the checkout moved, delete a graph index — plus the filesystem grants of the graph service user. All commands are thin adapters over the graph service: the confinement gates and the audit trail live there, and a refusal prints its reason and exits 1 (loud, never a traceback). Full guide: [project-graph.md](project-graph.md).

### `graph register PROJECT ROOT`

Register a project root (the CLI twin of the `vesma_register_project` MCP tool). The root must exist, be an absolute path, carry a packaging manifest or `.git`, and not be `$HOME` / the filesystem root. Idempotent when the same root is already registered. Registers as `source="operator"` — the MCP agent-registration gate does not apply to this path.

```text
vesma graph register PROJECT ROOT [--agent ID]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--agent` | `cli-operator` | Audit actor (PG7 attribution). |
| `--config / -c` | — | Path to `config.yaml`. |

### `graph repoint PROJECT NEW_ROOT`

Re-point a ghost registration (root moved on disk) at its new location: rewrites the root and purges the stale index — it describes the OLD tree, which is derived, rebuildable data. The next index run rebuilds fresh.

```text
vesma graph repoint PROJECT NEW_ROOT [--agent ID] [--reason TEXT]
```

`--reason` defaults to `graph-repoint`.

### `graph delete PROJECT`

A LIVE registration (root exists on disk) loses only its derived index — the registration row stays. A GHOST (root gone) is removed ENTIRELY — index and registration row — behind the evidence gate: `--force` plus `--confirm-name PROJECT` (echo of the name).

```text
vesma graph delete PROJECT [--force --confirm-name PROJECT] [--agent ID] [--reason TEXT]
```

`--reason` defaults to `graph-delete`; `vesma graph register` brings a deleted ghost registration back when needed.

### `graph grant ZONES...`

Open one or more ZONES — top-level directories such as `~/LABs` — for the graph service user: everything under a granted zone is natively visible, no per-project grants. No sudo. The private home itself (mode 700) stays the only wall; its traverse-only entry is part of every plan — that is what lets the service reach the zone at all. Honest trade-off: the service user can read world-readable files under your home; private files (0600/0700) stay private.

```text
vesma graph grant ~/LABs [--service-user USER] [--dry-run]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--service-user` | `vesma` | The system user the vesma service runs as. |
| `--dry-run` | `false` | Print the plan without touching anything. |
| `--config / -c` | — | Path to `config.yaml`. |

### `graph revoke ZONES...`

Close granted zones again — multi-zone safe: an ACL entry another still-granted zone needs (the home traverse keystone, a shared ancestor) stays in place until the LAST zone using it is revoked. The grants journal (`~/.config/vesma/graph-grants.json`) decides what is shared. Same options as `grant`.

### `graph grants list`

Show every issued grant as it stands NOW: the journal records what was granted, `getfacl` verifies what still IS — each zone reports `granted`, `MISSING` or `drifted` (perms changed by other means), with the home traverse keystone alongside. `--json` emits the state for scripting. Works natively on the host and inside distrobox (the transport is chosen per environment).

```text
vesma graph grants list [--service-user USER] [--json]
```

Exit codes: `0` success · `1` any service/gate refusal (registration gates, ghost gate, grant errors).

### Example

```bash
vesma graph register vesma ~/LABs/Projects/Project-Vesma/vesma
vesma graph grants list
vesma graph grant ~/LABs --dry-run
vesma graph delete old-project --force --confirm-name old-project
```

---

## `awareness`

Operator surface for the native awareness heartbeat (ADR-0035): view and
switch the delivery mode, and read the wave-0 gate metrics from the metrics
sidecar — no manual YAML edit, no raw SQL.

### `awareness get`

Show `awareness.native_heartbeat_mode` twice: the RAW value as written in
the resolved config file, and the EFFECTIVE value (the settings the next
server start will load — env overrides included). When the canonical env
override `VESMA_AWARENESS__NATIVE_HEARTBEAT_MODE` is set, the output names
it (`config file > env` per the dual-source precedence).

```bash
vesma awareness get
#   config file: /home/you/.vesma/config.yaml
#   awareness.native_heartbeat_mode: shadow
#   effective: shadow
```

### `awareness set`

Switch the heartbeat mode end-to-end:

```bash
vesma awareness set shadow   # off | shadow | canary | on
```

The value is validated against the born-final mode ladder — an unknown
value is refused with the allowed list and nothing is written. The write
is atomic (tmp + rename) and preserves every other mapping in the file
(missing `awareness:` section is created additively). Because a running
server reads the config once at startup, the command always prints the
restart note; when the `vesma service` supervisor answers on its control
socket, the output names the exact restart verb.

| Mode | Meaning (ADR-0035) |
|------|--------------------|
| `off` *(default)* | The kill switch — the contour is fully inert. |
| `shadow` | Wave 0: compose + events in the metrics sidecar, nothing rendered. |
| `canary` | Wave 1: the envelope renders as the last `TextContent`. |
| `on` | Wave 2: full delivery. |

### `awareness stats`

Print the wave-0 gate metrics read from the `awareness_events` table of the
metrics sidecar (`<data_dir>/metrics.sqlite`) through the sink's own
connection — no raw SQL:

| Output | Meaning |
|--------|---------|
| `tool_call (denominator)` | Every dispatched MCP call — the funnel denominator. |
| `peer_write` | Write-class calls (the freshness numerator's start stamp). |
| `delta_available` / `heartbeat_delivery` | Probe hits and delivered tails, with the calm/delta split. |
| `heartbeat_suppressed` | Deliveries suppressed, broken down by reason (`rate_cap`, `probe_error`, …). |
| `tail token cost` | Sum and mean estimated tail tokens over the window's deliveries (budget input). |

| Option | Default | Description |
|--------|---------|-------------|
| `--window-hours / -w` | `24` | Window in hours (1..2160). |
| `--project / -p` | — | Scope the funnel to one project slug. |
| `--config / -c` | — | Path to `config.yaml`. |

### Example

```bash
vesma awareness stats
# awareness heartbeat — wave-0 funnel (window 24h)
#   tool_call (denominator): 812
#   peer_write: 23
#   delta_available: 9
#   heartbeat_delivery: 9
#     — state: calm 2 / delta 7
#   heartbeat_suppressed: 0
#   conflict_hint_emitted: 1
#   tail token cost: sum 640 over 9 deliveries (mean ~71)
#   sidecar: /home/you/.vesma/data/metrics.sqlite
```

A missing sidecar prints a hint line and exits 0 (a broken metrics plane
must not make console reads fatal). Output is aggregates-only — identity
slugs never print (zero peer content, ADR-0035 CWE-359 posture).

### Related

- Mode ladder semantics: [mcp-tools.md](mcp-tools.md#native-awareness-heartbeat-adr-0035)
- Decision record: [ADR-0035](../../project/adr/0035-native-awareness-delivery.md)

---

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success — including honest no-op paths (an already-tombstoned `delete`, "nothing to fetch", dry-run previews) |
| 1 | User / runtime error: bad argument values, refused operations (unknown id, tombstoned row, supervisor refusal), and failure verdicts (`tags validate` violations, `ledger verify` mismatch, `health check` FAIL, `doctor` FAIL) |
| 2 | Usage error — unknown flag or missing required argument (the click/Typer default). Deliberate overloads: `vesma doctor` warnings-only; `vesma doctor heal` warnings-only; `vesma health check` config/usage-layer error; `vesma metrics session-type` missing/unknown arguments |
| 3 | Command-specific outcome — see the table below |

The CLI does not return non-zero for "no results" — `vesma search` exits 0 with an empty table. WARN and SKIP never flip an exit code; only FAIL does.

### Command-specific exit codes

Commands with semantics beyond the convention above (verified against the CLI source; `vesma <cmd> --help` names the ladder where one exists):

| Command | Code | Meaning |
|---------|------|---------|
| `vesma doctor` | 0 / 1 / 2 | all checks passed / at least one check FAIL / warnings only, nothing broken |
| `vesma doctor heal` | 0 / 1 / 2 / 3 | clean (or nothing to heal) / refusals or a verification defect / warnings only / hollow owning carrier (takes precedence) |
| `vesma health check` | 0 / 1 / 2 | no FAIL / at least one FAIL / config or usage error (WARN/SKIP never flip the code) |
| `vesma tags validate` | 1 | tag-contract violations exist — CI-friendly gate |
| `vesma ledger verify` | 1 | hash mismatch on at least one row |
| `vesma fetch` | 1 | declined confirmation, resolution failure, or any record failed to fetch/import; gate refusals stay 0 with a warning |
| `vesma metrics session-type` | 2 / 1 | missing/unknown arguments / no metrics sidecar or write failure |
| `vesma integration setup` / `update` | 3 | carrier-shadow refusal or carrier-redirect refresh gate — nothing was deployed |
| `vesma self-update` | 0 / 1 / 2 / 3 | up to date or applied / refused before any change / applied then auto-rolled back / ROLLBACK INCOMPLETE |
| `vesma migrate-store` | 0, 2–16 | its own ladder — e.g. 2 usage error, 3 discovery refused (explicit `--from` required), 7 already migrated; each class is named in the command's help |
| `vesma config validate` | 0 / 1 | valid / invalid |

> Scripts should test the specific command's contract, not just "non-zero means broken": exit 3 on `self-update` (rollback incomplete) and exit 3 on `doctor heal` (hollow carrier) demand different follow-ups.

---

## See also

- [getting-started.md](getting-started.md) — first-run walkthrough
- [mcp-tools.md](mcp-tools.md) — the same capabilities exposed over MCP
- [http-api.md](http-api.md) — the same capabilities exposed over HTTP
- [context-filter.md](context-filter.md) — filter profiles used by `add --dry-run` and `filter`
- [tag-contract.md](tag-contract.md) — the tag schema enforced here
- [runbooks/migrate.md](../admin/runbooks/migrate.md) — operational migration guide
- [architecture overview](../architecture/overview.md) — system shape

---

_Last updated: 2026-12-25_
