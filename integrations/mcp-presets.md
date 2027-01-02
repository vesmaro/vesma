# Connect Vesma to any harness — one-line MCP presets

**🌐 Language / Язык:** English · [Русский](../docs/ru/user/integration-guide.md#однострочные-mcp-пресеты)

Every MCP-capable harness connects to Vesma over the same stdio wire
(ADR-0017 D1): command `vesma`, args `["mcp-server"]`. Below — one line
(or one paste block) per harness. Pick yours and you are done.

**Prerequisite — install Vesma (one command):**

```bash
pip install vesma
```

> The MCP SDK is a core dependency (ADR-0023) — nothing extra to install.
> Isolated variant (installs the `vesma` CLI on `PATH` without touching your
> project environments): `uv tool install vesma` or `pipx install vesma`.

> ⚠️ The PyPI name is **`vesma`** (the bare slot has been ours since the rebrand —
> it is the primary channel). `mnemos-memory-server` remains live until deprecation
> and installs the same server under the legacy name.

No environment variables are required: the server defaults to
`~/.vesma/data` (store) and `~/.vesma/vault` (Obsidian mirror) and creates
both on first run. See [Tuning](#tuning) for custom locations.

---

## Which connection path for my harness?

Three levels — pick the strongest one your harness supports:

| Level | Harnesses | How |
|-------|-----------|-----|
| **1 · Native target** | VS Code Copilot, Cursor, Claude Code, Codex, Windsurf, Hermes Agent, ZCode, pi, any `~/.agents`-standard tool | `vesma integration setup --target <name>` — deploys the skill pack *and* registers the MCP server in one pass |
| **2 · One-line preset** | OpenCode, VS Code (or any Level-1 harness without the CLI installed) | paste one block from this page |
| **3 · Adapter template** | anything else that speaks MCP stdio | [adapter-template.md](adapter-template.md) — Connect / Expose / Configure |

The full behavioral-deployment mechanics (instructions, skills, prompt mode,
agent wiring) live in the
[integration guide](../docs/en/user/integration-guide.md).

---

## Cursor

Native target (deploys the pack and registers MCP in one pass):
`vesma integration setup --target cursor`. Manual path below.

Config file: `~/.cursor/mcp.json`. Paste this one line inside the `mcpServers`
object (create the file if it is your first server):

```json
"vesma": { "type": "stdio", "command": "vesma", "args": ["mcp-server"] }
```

Fresh setup — create the whole file in one shell line (overwrites an
existing `mcp.json`; otherwise paste the line above into its `mcpServers`):

```bash
echo '{"mcpServers":{"vesma":{"type":"stdio","command":"vesma","args":["mcp-server"]}}}' > ~/.cursor/mcp.json
```

Then restart Cursor (or reload the window). The `vesma_*` tools appear in the
tools list.

## Claude Code

Native target (deploys the always-on block into `~/.claude/CLAUDE.md` and
merges the server into `~/.claude.json` at user scope — preserving Claude
Code's own state keys): `vesma integration setup --target claude-code`.
Manual path below.

One shell line (registers at user scope — available in every project):

```bash
claude mcp add --scope user vesma -- vesma mcp-server
```

Equivalent manual config — `~/.claude.json`, top-level `mcpServers`:

```json
{
  "mcpServers": {
    "vesma": { "type": "stdio", "command": "vesma", "args": ["mcp-server"] }
  }
}
```

Verify with `claude mcp list`. Restart running sessions to pick the server up.

## Codex

Native target (injects the always-on block into `~/.codex/AGENTS.md` and
merges the `[mcp_servers.vesma]` table into `config.toml`, byte-preserving
everything else): `vesma integration setup --target codex`. Manual path
below.

Config file: `~/.codex/config.toml`. Paste this block (note the underscore
key — `mcp_servers`, not `mcp.servers`):

```toml
[mcp_servers.vesma]
command = "vesma"
args = ["mcp-server"]
```

One shell line for a fresh setup:

```bash
mkdir -p ~/.codex && printf '\n[mcp_servers.vesma]\ncommand = "vesma"\nargs = ["mcp-server"]\n' >> ~/.codex/config.toml
```

## Windsurf

Native target (MCP-only — Windsurf's built-in `memories/` directory and its
UI-managed workspace rules are never touched):
`vesma integration setup --target windsurf`. Manual path below.

Config file: `~/.codeium/windsurf/mcp_config.json` (reachable from the Cascade
toolbar: hammer icon → Configure). Paste inside `mcpServers`:

```json
"vesma": { "type": "stdio", "command": "vesma", "args": ["mcp-server"] }
```

Fresh setup — create the whole file in one shell line (overwrites an
existing `mcp_config.json`; otherwise paste the line above into `mcpServers`):

```bash
mkdir -p ~/.codeium/windsurf && echo '{"mcpServers":{"vesma":{"type":"stdio","command":"vesma","args":["mcp-server"]}}}' > ~/.codeium/windsurf/mcp_config.json
```

## OpenCode

Config file: `~/.config/opencode/opencode.json` (global) or `opencode.json`
in the project root. Paste inside the top-level `mcp` object (note the
`"local"` type and the command **array** — OpenCode's own dialect):

```json
"vesma": { "type": "local", "command": ["vesma", "mcp-server"] }
```

Fresh setup — create the whole file in one shell line (overwrites an existing
config; otherwise paste the line above into `mcp`):

```bash
mkdir -p ~/.config/opencode && echo '{"$schema":"https://opencode.ai/config.json","mcp":{"vesma":{"type":"local","command":["vesma","mcp-server"]}}}' > ~/.config/opencode/opencode.json
```

Restart OpenCode — the `vesma_*` tools appear in the tools list.

## Pi

[Pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent)
(npm `@earendil-works/pi-coding-agent`) has **no built-in MCP client by
design** — tools arrive via TypeScript extensions, so there is no JSON
config to paste. Vesma ships a bridge extension that spawns the server over
stdio (the same `vesma mcp-server` wire) and registers every `vesma_*`
tool as a native Pi tool:

```bash
vesma integration setup --target pi
```

That deploys:

- `~/.pi/agent/extensions/vesma-mcp.ts` — the MCP bridge (this IS the
  registration; Pi loads extensions from that directory automatically)
- `~/.pi/agent/skills/<name>/SKILL.md` — the skill pack, nested layout

Restart Pi (or run `/reload` inside a session) and the `vesma_*` tools
appear; `/vesma` reconnects the bridge on demand (legacy alias: `/vesma`).
Manual fallback — copy
`integrations/extensions/vesma-mcp.ts` from the repo into
`~/.pi/agent/extensions/`. Override the server binary with the
`VESMA_BIN` environment variable when `vesma` is not on `PATH`.

Note: Pi also reads `~/.agents/skills/`; when both the `pi` and `agents`
targets are deployed, prefer `--target pi` to avoid duplicate skill
listings.

## VS Code Copilot

Native target (deploys the skill pack and registers MCP in one pass):
`vesma integration setup --target copilot`. Manual path below.

Manual path — add to VS Code **User** `mcp.json` (`~/.config/Code/User/mcp.json`
on Linux/macOS) or the workspace `.vscode/mcp.json`:

```jsonc
{
  "servers": {
    "vesma": { "type": "stdio", "command": "vesma", "args": ["mcp-server"] }
  }
}
```

The `vesma_*` tools appear in the Copilot Chat tools picker.

## ZCode · Claude Code · Codex · Cursor — the `~/.agents` standard

One install covers every harness that reads the standard locations:

```bash
vesma integration setup --target agents   # skills + MCP for the ~/.agents standard
vesma integration setup --target zcode    # ZCode-native skills + MCP config
```

`agents` deploys the skill pack to `~/.agents/skills/<name>/SKILL.md` and
registers the MCP server in `~/.agents/mcp.json` (additive merge — existing
servers survive). The `zcode` target does the same for `~/.zcode/`.

## Hermes Agent

Hermes does not use the stdio preset — it embeds Vesma **in-process** through
a native `MemoryProvider` plugin (no server process at all):

```bash
pip install vesma
vesma integration setup --target hermes
```

Full walkthrough: [Hermes section of the integration
guide](../docs/en/user/integration-guide.md#hermes-agent).

## Sync-on-connect shim (injector plane / hub plugins)

When Vesma runs behind the shared local HTTP MCP injector plane (`vesma serve`
+ injector on `VESMA_URL`, default `http://127.0.0.1:8789/mcp/`), plugin
flavors in the [vesmaro/agent-plugins](https://github.com/vesmaro/agent-plugins)
hub launch the sync-on-connect wrapper `vesma-connector.sh` instead of spawning
a standalone stdio process per client.

The canonical upstream copy ships in this repository at
[`integrations/mcp/vesma-connector.sh`](mcp/vesma-connector.sh) (byte-identical
to the hub plugin copies `plugins/vesma/<flavor>/mcp/vesma-connector.sh`,
mode `0755`, LF line endings). On every MCP (re)connect it:

- enforces the pure-bash loopback-only guard on `VESMA_URL` (refusing off-box
  URLs before any credentials move) and checks that `python3` is available;
- discovers `vesma` across `PATH`, `~/.local/bin`, `~/.vesma/venv/bin`, and
  macOS pip-user paths (`~/Library/Python/3*/bin`), running at most one
  best-effort user-scope `vesma self-update` per 6h TTL when the CLI trails the
  plugin manifest version (never downgrading);
- probes the injector plane and, on Linux/WSL, starts
  `vesma-mcp-injector.service` with a bounded 15s readiness wait (skipped on
  macOS/Darwin where systemd is absent);
- hands off the stdio session via `exec "$CLI_BIN" mcp-bridge` without ever
  editing harness config files.

The script lives under `integrations/mcp/` — deliberately outside the
text-mirrored pack trees (`integrations/{skills,agents,instructions}`) — so it
ships inside the wheel via `integrations/` without colliding with hub surface
mirroring. See [cli-reference.md](../docs/en/user/cli-reference.md) for
`vesma mcp-bridge` auth and environment options.

---

## Tuning

Optional environment variables on the server entry (defaults shown). The
names are the canonical `pydantic-settings` form (`VESMA_` prefix +
`vesma` section + `__` + field). The shorter variants that
`scripts/mcp-setup.sh` writes (`VESMA_DATA_DIR`, `VESMA_VAULT__VAULT_PATH`)
work as #139 compatibility aliases; the canonical names remain the
documented form and win when both are set:

| Variable | Default | Purpose |
|---|---|---|
| `VESMA_VESMA__DATA_DIR` | `~/.vesma/data` | SQLite store location |
| `VESMA_VESMA__VAULT_PATH` | `~/.vesma/vault` | Obsidian vault mirror |

Example — Claude Code with an explicit store path (expanded by your shell):

```bash
claude mcp add --scope user vesma \
  --env VESMA_VESMA__DATA_DIR="$HOME/.vesma/data" \
  --env VESMA_VESMA__VAULT_PATH="$HOME/.vesma/vault" \
  -- vesma mcp-server
```

No secrets belong in these entries — Vesma on loopback needs no API key.

## Verify the connection

Probe the wire directly (harness-independent — talks stdio):

```bash
printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"0.0.0"}}}\n' | vesma mcp-server
```

A JSON-RPC reply with `"serverInfo":{"name":"vesma"...}` means the server
answers. Then ask your agent: *“use vesma_add to save a memory”* — a valid
roundtrip needs the [tag contract](../docs/en/user/tag-contract.md):
one `project:<slug>`, your OWN `agent:<slug>` (the slug your token
authenticates as — a foreign one is rejected) plus at least one
`vesma:<subtype>`; the executor role goes into the optional
`specialist` parameter (the old role-in-tag pattern, e.g.
`agent:tech-lead`, is deprecated).

For any harness not listed here, copy the
[adapter template](adapter-template.md) (Connect / Expose / Configure +
acceptance checklist).
