# Getting Started

**🌐 Language / Язык:** English · [Русский](../../ru/user/getting-started.md)

> The complete Vesma user lifecycle: install → service → integration →
> doctor → updates → legacy cleanup. Current for release 6.24.1. The store
> home is `~/.vesma/` (since 6.0.0; the 5.x move is covered in
> [migration-6-0.md](migration-6-0.md)).

Vesma is a standalone memory & knowledge server for AI agents. One utility —
`vesma` — drives the whole cycle: installs the package, deploys the service,
connects agent harnesses, checks health and updates itself. Every command on
this page works on a clean Linux / macOS / WSL2 machine.

The lifecycle:

```mermaid
flowchart LR
    A[Install<br>pip / uv tool / npm / ghcr] --> B[Service<br>vesma service install + run]
    B --> C[Integration<br>vesma integration setup]
    C --> D[Verify<br>vesma doctor]
    D -->|loop| E[Update<br>vesma self-update]
    E --> B
    F[Legacy install] -->|cleanup| A
```

For general context see the [architecture overview](../architecture/overview.md). The
full CLI command reference lives in [cli-reference.md](cli-reference.md); every MCP
tool is documented in [mcp-tools.md](mcp-tools.md), every HTTP endpoint in
[http-api.md](http-api.md).

> **Tip (since 5.6.2).** `-h` works at every level — `vesma -h`, `vesma service -h`,
> `vesma service start -h`. Forgot the flags — append `-h` to any command.

---

## Installation

Vesma is published on PyPI as **`vesma`** (the bare slot has been ours since the
rebrand). Pick a channel:

| Channel | Command | What you get |
|---------|---------|--------------|
| **install.sh** — the recommended default | `curl -fsSL https://raw.githubusercontent.com/vesmaro/vesma/main/scripts/install.sh \| bash` | server + CLI in vesma's OWN venv (`~/.local/share/vesma/venv`), `vesma` on `PATH`, nothing else touched |
| **uv tool / pipx** — isolated | `uv tool install vesma` · `pipx install vesma` | same isolation, managed by your tool manager (update with `uv tool upgrade vesma` / `pipx upgrade vesma`) |
| **pip** — bare, into user-site | `pip install --user vesma` | server + `vesma` CLI + REST API + MCP server in the user site |
| **npm** | `npm install -g @vesmaro/vesma` | CLI + MCP server from the npm channel |
| **ghcr container** | see the block below | the server in one command, nothing installed into the system |
| **`vesma self-update apply`** | for an existing Vesma install | updates the pip distribution via the utility itself (see [Updates](#updates)) |

### Why the default install is an isolated venv

Vesma never writes into environments it does not own — that is a hard rule
(since the 6.2.0 update-apply fix, 2026-10-18). `scripts/install.sh` creates a
vesma-owned venv at the canonical layout path `~/.local/share/vesma/venv`
(`XDG_DATA_HOME`-honored), installs the package there and drops a `vesma`
launcher into `~/.local/bin` — pipx/uv-tools style: your system Python, other
projects' venvs and agent-harness environments stay untouched. The installer
writes an ownership marker (`.vesma-venv` inside the venv root), which
`vesma self-update apply` reads as the proof that the venv is vesma's and
upgrades it **in place**. Running `vesma self-update apply` from any OTHER
environment — another product's venv, a pipx/`uv tool` tree — refuses loudly
with the proper update path named instead of writing into someone else's
environment.

> **PEP 668 (externally-managed environments).** Debian 12+, Ubuntu 23.04+
> (24.04 included) and recent Fedora mark their system Python as
> externally-managed: a bare `pip install vesma` there fails with
> `externally-managed-environment`. That is the OS protecting its own Python —
> the documented answer is the isolated default above (install.sh, `uv tool`,
> `pipx`), not `--break-system-packages`. For an existing bare user-site
> install, `vesma self-update apply` detects the externally-managed
> interpreter (the `EXTERNALLY-MANAGED` stdlib marker) and appends
> `--break-system-packages` for you; new installs should not need it.

Plus external LLM enrichment: `pip install "vesma[ollama]"` — also `openai`,
`anthropic`, `gemini`.

> **One package, no extras.** Since 4.1.0 the MCP SDK is a core dependency (ADR-0023):
> the base install serves agent harnesses out of the box, and the legacy `[mcp]`
> extra remains an empty no-op alias so old commands and snippets keep working.
> The `vesma-embed-v1` embedding model (~30 MB) ships inside the wheel: search works
> fully offline, on CPU, with no downloads and no API keys.

> ⚠️ **Names.** The product and the CLI are `vesma` (`pip install vesma`). The
> pre-rebrand package `mnemos-memory-server` lives until deprecation and installs
> the same server (`pip install "mnemos-memory-server[ollama]"` works through the
> whole dual period). `vesma-memory-server` is our live mirror alias of the same code.

### Interactive prompts (install.sh)

A default `install.sh` run ends with up to three yes/no prompts (each reads
`[Y/n]` — Enter accepts the default). What each one does:

| Prompt | Answering yes… | No VS Code / no Copilot on this machine? |
|--------|----------------|------------------------------------------|
| `Set up VS Code MCP integration now? [Y/n]` | registers the Vesma MCP server in VS Code (Copilot) via `mcp-setup.sh` | answer `n` — nothing is written; the setup script can run later |
| `Deploy agent integration pack (instructions+skills+prompts)? [Y/n]` | deploys the behavioral pack to every detected harness (`vesma integration setup` under the hood) | answer `y` is still safe — it targets only harnesses it actually finds; none detected means a no-op |
| `Wire Vesma MCP to all Copilot agents? [Y/n]` | adds the `vesma_*` MCP tools to Copilot agent frontmatters | answer `n` — it touches only Copilot agent files |

Every prompt has a silent form for scripts and CI: `--mcp` / `--no-mcp`,
`--instructions` / `--no-instructions`, `--wire-agents` /
`--no-wire-agents`. The pack and the wiring can be (re)deployed later at any
time with `vesma integration setup` — idempotent.

### What you should see

Run the recommended channel:

```bash
curl -fsSL https://raw.githubusercontent.com/vesmaro/vesma/main/scripts/install.sh | bash
```

The tail of a successful run (verbatim):

```text
✓  Vesma installed. Next steps:
  • Run 'vesma completion' to enable shell autocompletion
  • Run 'vesma integration setup' to deploy behavioral instructions to your agent harness
  • Run 'vesma doctor' to verify your installation
✓  Try it:
    vesma add 'Hello' --tags project:test,agent:setup,vesma:learning
    vesma search 'Hello'
```

Then bring the service up and verify it the way [Service](#service-vesma-service)
describes:

```bash
vesma service install                        # manifests, dirs, venvs, the unit
systemctl --user enable --now vesma.service  # autostart (Linux, systemd user)
vesma service health                         # expect: OK
```

`vesma service health` answering `OK` is the confirmation that the deployment
is live; `vesma doctor` is the full-install gate.

### Container in one command

The image is published to `ghcr.io/vesmaro/vesma`; `docker` works too — replace
`podman` with `docker`:

```bash
export VESMA_API__TOTP_MASTER_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
podman run -d --name vesma \
  -p 8787:8787 \
  -v vesma-data:/data \
  -v vesma-vault:/vault \
  -e VESMA_API__TOTP_MASTER_KEY="${VESMA_API__TOTP_MASTER_KEY}" \
<!-- version:image -->
  ghcr.io/vesmaro/vesma:6.24.1
<!-- /version:image -->

curl -s http://localhost:8787/health | jq
```

<!-- version:tags -->
Tags: `6.24.1` (pinned) · `:latest` (rolling).
<!-- /version:tags -->

Full guide: [container-deployment.md](../admin/runbooks/container-deployment.md).

### Pinning a version

<!-- version:pip -->
```bash
pip install vesma==6.24.1
```
<!-- /version:pip -->

<!-- deprecated-note: the 4.x line shipped as vesma_memory_server-*.whl; since 5.0.0 the release
artifact is vesma-<version>-py3-none-any.whl (attached to the GitHub release and published on
PyPI — `pip install vesma` installs the same wheel). -->

### Prerequisites

| Tool | Version | Why |
|------|---------|-----|
| Python | ≥ 3.11 | Minimum runtime (solved via `pip` — no manual venv needed) |
| `uv` or `pipx` | latest | Optional, for an isolated tool install |

> **OS note.** Vesma is developed on Linux (Arch, Fedora, Ubuntu 22.04+) and
> regularly smoke-tested on macOS. Windows works through WSL2. The systemd unit in
> `contrib/systemd/` is Linux-only.

> **Not every Linux.** Two install-failure classes to know before you start:
>
> - **musl / Alpine is not supported.** The `onnxruntime` dependency (the embedding
>   runtime) publishes no musllinux wheels, so on Alpine `pip install vesma` fails
>   with `No matching distribution found for onnxruntime>=1.20`. There is no wheel
>   to install — take the [container](../admin/runbooks/container-deployment.md).
> - **Bare Debian / Ubuntu / Fedora images ship without `python3`/`pip`**, and where a
>   distro `pip` exists, it enforces PEP 668: a system-wide install is refused with
>   `error: externally-managed-environment`. Install with an isolated tool —
>   `uv tool install vesma` or `pipx install vesma` (they manage their own
>   environments and bypass the guard) — or take the container.

> **Hardware.** The bundled `vesma-embed-v1` runs comfortably on a single CPU core.
> No GPU required. A 2 vCPU / 2 GB VM is enough for personal use.

> **venv — install flow only.** Creating a venv manually (python -m venv, hand-renamed
> directories like `venv-5.x`) is forbidden: the service layer expects venvs created by
> `vesma service install` (`~/.local/share/vesma/venv/` and `venvs/<name>/`). Old manual
> venvs are a sign of a legacy install — see
> [Cleaning up old installations](#cleaning-up-old-installations).

---

## Service (`vesma service`)

The service is the supervisor that drives the Vesma components over a control
socket: the embedded memory core, the board and child components from manifests.
It is also the right way to keep Vesma running on a machine (a systemd user unit).

| Command | Purpose |
|---------|---------|
| `vesma service install` | Deploys the service: component manifests, data dirs, venvs, the systemd user unit. Idempotent — re-running regenerates every artifact (hand edits to the unit are overwritten by design) |
| `vesma service run` | Runs the supervisor in the foreground: control socket + embedded core + components. Single-instance: when a live supervisor already answers on the socket, exits 0 |
| `vesma service status [component]` | The component state tree (running/stopped/failed + PID, uptime) as JSON |
| `vesma service health [component]` | The supervisor's own health verdict: OK / DEGRADED / FAIL with the reason. Use it after start/restart to confirm the component actually came up |
| `vesma service start {component}` | Start a component (idempotent: already-running is not an error) |
| `vesma service stop {component}` | Stop a component (idempotent); `--force` SIGKILLs a wedged process |
| `vesma service restart {component}` | A real stop-then-start cycle (not idempotent by contract) — to reload a config or manifest change |
| `vesma service logs {component}` | Recent component log lines (`--tail N`, default 100; `--follow`/`-f` streams until the source stops) |
| `vesma service uninstall [name]` | Remove one component or the whole installation (`--all`). Only files the install flow owns are removed (manifest, env file, venv); **component data dirs are preserved** |

The typical cycle:

```bash
vesma service install                 # manifests, dirs, venvs, the unit
systemctl --user enable --now vesma.service   # autostart (unit at ~/.config/systemd/user/vesma.service)
vesma service status                  # state tree — requires a live supervisor
vesma service health                  # health verdict after the start
vesma service logs core --follow      # tail a component's log
```

Without systemd (containers, manual mode) run the supervisor in the foreground:

```bash
vesma service run
```

Every client verb (status/health/start/stop/restart/logs) talks to the
supervisor over the control socket `${XDG_RUNTIME_DIR}/vesma/control.sock`;
`--socket` points at a non-default socket (tests, multi-instance machines).
When the socket does not answer, the command exits with a hint to start
`vesma service run`.

Under systemd logs go to journald (`vesma service logs` is a journalctl filter
by identifier); without systemd — to `~/.local/state/vesma/logs/<name>/` with
10 MB × 5 rotation. The contract admits no "third place" for logs.

---

## Components

Vesma ships a component bundle — `board` (the local dashboard) and `metrics` —
and accepts **operator-authored components**: any valid manifest dropped into
`~/.config/vesma/components.d/`. Two canonical verb families drive them all
(CLI topology v2): the registry verbs on `vesma service components`
(`install` / `update` / `configs` / `status`) and the runtime verbs on
`vesma service` (`start` / `stop` / `restart` / `logs`):

```bash
vesma service components install --all   # manifests, per-component venvs, the systemd user unit
vesma service components status          # the registry: origin, version, live state
vesma service start --all                # or NAME — bare calls never bulk-mutate
vesma service logs board --follow        # tail one component's log
```

`vesma service components install --all` is the same full installation as
`vesma service install`; afterwards `vesma service components status` is the
one-look answer — it reads disk state and works even with the supervisor
down, marking the live column explicitly when it cannot reach it. Bare
lifecycle calls (`vesma service start` without a NAME or `--all`) refuse
loudly — they are never bulk mutations.

**Operator-authored components.** A manifest you place in `components.d`
yourself is yours: the engine never rewrites it — `vesma service components
update NAME` on such a file is refused with "managed by operator, edit the
file". Only the bundled manifests (`board`, `metrics`) are regenerated from
the release bundle (`vesma service components update NAME` / `--all`; the
previous bytes are kept as a `.pre-regen.bak` backup).

The full verb reference with exit codes lives in
[cli-reference.md](cli-reference.md#component-commands).

---

## Doctor

`vesma doctor` is one command over the whole local installation:

```bash
vesma doctor
```

Every check prints PASS / WARN / FAIL with a concrete fix hint.
Exit codes: `0` — healthy, `1` — at least one FAIL, `2` — warnings only.
`--json` emits the results for scripts and CI.

Four subcommands:

| Command | Purpose |
|---------|---------|
| `vesma doctor fix` | Auto-repairs WARN-level findings: stale integration files → `integration update`, unwired agents → `integration setup`, missing MCP registration → registration. `--dry-run` previews what would be fixed without executing. FAIL-level checks are never auto-fixed |
| `vesma doctor service` | Checks the service installation against the layout contract (DR-01…DR-13): rights and ownership of directories, venv integrity, user-site leaks, venv uniqueness, unit drift. Read-only: findings carry a ready fix command, but the doctor never executes anything itself |
| `vesma doctor paths` | The paths table — where every artifact lives (config, data dir, DB, vault, cache, completion) — without running any checks |
| `vesma doctor heal` | Moves OUR stamped duplicate artifacts (`vesma-*` + `vesma-integration` stamp) off the healable skill surfaces (`~/.agents/skills`, `~/.copilot/skills`, `~/.zcode/skills`) into a timestamped backup when a live plugin carrier owns the layer; runs a composite verification with automatic rollback. Dry-run preview by default — `--apply` executes. Read-only by design for `mcp.json` and every vendor-state surface |

> **Legacy spelling.** The old `vesma doctor --fix` flag is still accepted but prints a
> deprecation hint — since 5.6.2 the canon is `vesma doctor fix` (a subcommand).

The full developer gate (contributors only): clone the repository,
`uv sync --extra dev`, then `make verify` — ruff + mypy `--strict` +
bandit + pip-audit + the test suite. If `pip-audit` complains about a pinned CVE,
see the [dependency update runbook](../admin/runbooks/dependency-updates.md).

---

## Self-heal (Phase 2)

`vesma doctor heal` repairs one defect class: **stamped duplicates** — copies of
Vesma's own skill artifacts (the `vesma-*` prefix carrying the
`vesma-integration` ownership stamp) that ended up in the skills surfaces
`~/.agents/skills`, `~/.copilot/skills` or `~/.zcode/skills` underneath a live
plugin carrier.

```bash
vesma doctor heal            # preview the plan — zero mutations (default)
vesma doctor heal --apply    # execute the plan
```

- **Dry-run is the default.** Without `--apply` the command prints the move plan
  and changes nothing.
- **Moves, never deletions.** Every duplicate is relocated with one atomic rename
  into a timestamped backup — `~/.local/share/vesma/backups/skills-prune-<UTC>` —
  so every heal stays reversible.
- **Verification with auto-rollback.** After the moves a composite check runs; if
  it fails, the whole batch moves back out of the backup automatically and the
  defect is reported loudly.
- **Backups expire in 14 days.** Timestamped backup directories older than that
  are purged only during an explicit healer run — never in the background.
- **Hard boundary.** `mcp.json` and any MCP/config files are forbidden to the
  healer — always.
- **A hollow carrier refuses its surfaces (exit 3).** An owning carrier detected
  WITHOUT a skills payload ("hollow carrier" — e.g. a plugin present but its
  skills payload missing or not yet synced) refuses every surface it owns at
  PLAN time: the report prints one loud row per hollow carrier (surface, carrier
  root, owning-channel repair command) and those surfaces plan no moves. The
  command exits `3` — this takes precedence over the other codes. The repair
  belongs to the owning channel, not the healer: the plugin owner or the hub
  release train (for the zcode harness cache: `plugin-sync install`); fix the
  carrier, then re-run the heal.
- **Machine-wide carrier coverage, one home per run.** The plan's carrier probe
  sweeps every known home of the machine — the served home, its distrobox
  siblings (`.distrobox/*/home`) and the extras in
  `VESMA_INTEGRATION_EXTRA_HOMES` — read-only. Surfaces of a home outside that
  sweep (a HOST home) are healed by pointing the run at it explicitly:
  `vesma doctor heal --home /path/to/that/home`.
- **Verify after restart.** Live harnesses may cache their skill lists; after a
  heal the report marks affected surfaces "verify after restart" instead of
  promising live freshness.

The cross-tool self-heal interface contract (healing stamped artifacts inside
another tool's carrier stores) lives separately in the
[project seam document](../../project/him-seam-plugin-sync-heal.md) — vesma does
not invoke or parse that tool in Phase 2.

---

## Health check

Where `vesma doctor` answers "is the installation intact", `vesma health check`
answers "does the functionality actually work": seven functional probes (memory
roundtrip, compress/retrieve, assemble/usage, graph status, recall recency,
transport, hooks wiring) with a text or JSON report and exit codes 0/1/2. Every
run with history on writes into the metrics sidecar; `vesma health trends --out
health.html` renders the accumulated picture as a self-contained offline HTML
page. Details in the [CLI reference](cli-reference.md#health).

---

## Integration and MCP

**Manual MCP setup is cancelled.** Do not paste blocks into `mcp.json` or the
native harness configs by hand — the utility is the only path. (Old manual
registration snippets you may find in earlier docs no longer need to be applied.)

### Deployment

```bash
vesma integration setup
```

One non-interactive pass: detects every harness on this host, registers the MCP
server in each supported one, deploys the behavioral pack (instructions, skills,
prompt mode) and wires all agents. Idempotent: re-running refreshes stale files
without duplicating. A failure on one target never blocks the remaining targets.

| Flag | Effect |
|------|--------|
| `--target <name>` (`-t`, repeatable) | Only the named harnesses: `copilot`, `zcode`, `pi`, `hermes`, `claude-code`, `cursor`, `codex`, `windsurf`, `agents`… |
| `--no-wire-agents` | Skip agent MCP wiring |
| `--select a,b` | Wire only the named agents |
| `--no-mcp` | Skip MCP server registration |
| `--dry-run` | Show what would be deployed without writing |
| `--home <path>` | Deploy into an alternate home (another container, a dotfiles checkout) |

### Updating what is deployed

After a package upgrade, refresh the deployed files:

```bash
vesma integration update            # all harnesses
vesma integration update -t zcode   # one harness only
```

Only files carrying an outdated pack version stamp are touched. The carrier
probe behind these verbs is machine-wide: it covers the primary home, its
distrobox siblings (`~/.distrobox/*/home`) and the extras in
`VESMA_INTEGRATION_EXTRA_HOMES`. When a live plugin carrier owns a surface and
is older than this release — or its freshness cannot be proven — the command
prints the owning channel's refresh command and exits `3` (details in the
[integration guide](integration-guide.md)). The other verbs
of the group: `vesma integration detect` (what is detected and where it is
deployed), `vesma integration verify` (compare deployed files against the
shipped pack), `vesma integration uninstall` (removes only files carrying the
pack's stamp).

### Memory status

At any moment you can see how memory is attached to every detected harness:

```bash
vesma integration memory
```

A read-only report per harness: pack state (stamps), MCP registration (server
keys only), local store markers and the active priority mode
(`overlay+mirror` by default; ADR-0034). The former spelling `vesma memory
status` still works as a hidden deprecated alias.

The full target and flag map is in the [integration guide](integration-guide.md);
copy-paste blocks for non-standard harnesses live in
[mcp-presets.md](../../../integrations/mcp-presets.md).

---

## Completion

```bash
vesma completion            # auto-detects $SHELL and installs
vesma completion zsh        # explicit: bash / zsh / fish
vesma completion --show-instructions   # manual install instructions, writes nothing
```

Installs the engine-backed scripts (`vesma __complete`): commands, subcommands,
options and option values at every level, with candidate descriptions (zsh and
fish show them; bash completes values only — its readline cannot render
descriptions). Idempotent: re-running rewrites the scripts and refreshes their
embedded version stamp.

`vesma doctor` knows about the stamp: a stale completion script yields a WARN
with the `vesma completion` fix command. Manual source lines for bashrc/zshrc —
in `vesma completion --show-instructions`.

---

## Your first record (CLI)

```bash
vesma add "Hello world" --tags "project:test,agent:getting-started,vesma:learning"
```

Expected output:

```text
✓ Saved: Hello world (550e8400-e29b-41d4-a716-446655440000) → store ~/.vesma/data/vesma.db
```

Vesma automatically:

1. **Wrote the entry to SQLite** at `~/.vesma/data/vesma.db` (created on first run).
2. **Mirrored it to your Obsidian vault** at `~/.vesma/vault/` as a markdown file with YAML frontmatter.
3. **Validated the tag contract** — `project:test` + `agent:getting-started` + `vesma:learning` is a valid trio. Skip one and you get `❌ Tag contract violation: ...` instead.

The tag contract is documented in [tag-contract.md](tag-contract.md). The short version: every memory needs **exactly one** `project:<slug>`, **exactly one** `agent:<slug>`, and **at least one** `vesma:<subtype>` (e.g. `vesma:learning`, `vesma:bug-pattern`, `vesma:decision`). The legacy `mnemos:` spelling is accepted as an input alias everywhere and normalized to the canon; stored tags keep the canonical `vesma:*` form.

> **Note.** A freshly added entry is **published immediately** (the default
> `immediate` visibility policy, ADR-0019 §2): clean content is stored
> `published` and searchable at once — full-text right away, the vector leg once
> the background pipeline indexes it (`vesma reindex` forces it). Only content
> the ingest gate refuses (danger detectors + secret scan) is stored `raw` and
> stays invisible — zero-loss: inspect it, fix it, re-add. The alternative
> `curated` policy (`VESMA_VESMA__VISIBILITY=curated`) holds entries `raw` until
> the refine cycle publishes them; the background processor (it runs in the MCP
> and HTTP API modes, and in a CLI-only deployment — `vesma processor start`)
> then clusters, synthesizes, quality-checks and publishes entries, and `vesma
> doctor` counts the pending ones as "awaiting refinement".

External content has its own subcommands (since 5.6.2): `vesma ingest url URL`
(a web page) and `vesma ingest file PATH` (a local file), both with `--dry-run`
to preview the context filter.

## Your first search

Hybrid search combines SQLite FTS5 full-text with vector similarity and merges
the rankings through Reciprocal Rank Fusion (RRF):

```bash
vesma search "hello"
```

Useful flags:

| Flag | Effect |
|------|--------|
| `--limit N` / `-l N` | Maximum results (default 10) |
| `--project P` / `-p P` | Restrict to a project slug |
| `--tags T` | Filter by tags (comma-separated) |
| `--published-only` | Only pipeline-published entries |

For programmatic access with extended options (vector weight, raw content, tag
filters) use the HTTP API — see [http-api.md](http-api.md).

---

## Your project indexes itself (the project graph)

Vesma can also index a project's **code structure** — file outlines, symbol
search, call tracing — with no source bytes stored. This is the
[project graph](project-graph.md), on by default. Since PG-0.5 it needs no
setup: **your project indexes itself**. The first MCP call (or a
`pre_llm_call` hook) an agent makes inside a directory carrying a packaging
manifest (`pyproject.toml`, `package.json`, `go.mod`, `Cargo.toml` or
`setup.py`) auto-registers and indexes the project in the background
(`auto_index`, audit reason `auto-first`). No explicit call, no instruction,
no skill.

What happens, in order:

1. Work in your project as usual — an agent calls any MCP tool there.
2. The first index runs in the background (`auto-first`); from then on a
   beacon line in `assemble_context` output reports graph freshness on its own.
3. Check it with `vesma_project_graph_status` (look up the `project_id` with
   `vesma_list_graph_projects`).

Don't want the auto path? Two switches in `config.yaml`:
`code_graph.auto_index: false` stops only the background auto path (the manual
graph tools keep working); `code_graph.enabled: false` turns the whole surface
off. Full walkthrough: [project-graph.md](project-graph.md).

---

## Connect your harness (MCP)

The MCP server is the primary integration surface: your agent harness spawns `vesma mcp-server` over stdio and gets the full `vesma_*` tool set. Pick your harness:

| Harness | Fastest path |
|---------|--------------|
| VS Code Copilot | `curl -fsSL …/scripts/mcp-setup.sh \| bash`, then reload the window |
| Claude Code | `vesma integration setup --target claude-code` (native `CLAUDE.md` + user-scope MCP), or `claude mcp add --scope user vesma -- vesma mcp-server` |
| Cursor | `vesma integration setup --target cursor`, or paste one line into `~/.cursor/mcp.json` |
| OpenCode | paste one block into `~/.config/opencode/opencode.json` |
| Codex / Windsurf | `vesma integration setup --target codex` / `--target windsurf` (native config merge), or one TOML / JSON block each |
| ZCode, pi, Hermes Agent | `vesma integration setup --target zcode` / `--target pi` / `--target hermes` |
| Anything else | [adapter-template.md](../../../integrations/adapter-template.md) |

**The full copy-paste instructions for every harness live on one page: [Connect Vesma to any harness](../../../integrations/mcp-presets.md).** The behavioral layer — instructions, skills, and prompt mode that make agents actually *use* the memory — is a separate one-pass step:

```bash
vesma integration setup
```

The plain command deploys to **all detected harnesses on this host and wires
all agents** — non-interactive and idempotent (re-running refreshes). Use
flags to narrow: `--target <name>` (repeatable) installs to a specific
harness, `--no-wire-agents` skips agent wiring. See the
[integration guide](integration-guide.md) for all targets and flags.

### Memory status

At any point, check how memory is attached to each detected harness:

```bash
vesma integration memory
```

A read-only report per harness: pack attachment (stamps), the MCP
registration (server keys only — vesma plus any external memory engines
seen in the harness config), the local store markers (existence/mtime,
never contents) and the active precedence mode (`overlay+mirror` by
default; ADR-0034). Canonical home since CLI topology v2; the former
`vesma memory status` spelling is a hidden deprecated alias.

Manual VS Code reference — user- or workspace-scope `mcp.json`:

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

> **Registry-key note.** The `"vesma"` key in MCP config files is the server *registry name* the integration layer reads and manages (`servers["vesma"]`) — it is untouched by the rebrand; the *command* is `vesma mcp-server`.

> **Tip — auto-collect mode.** Set `VESMA_AUTO_COLLECT=1` in the server's `env` block to make Vesma nudge your agent to call `vesma_save_context` every ~6 tool calls. See [mcp-tools.md#auto-collect-mode](mcp-tools.md#auto-collect-mode) for the trade-offs.

---

## Run the HTTP API (optional)

For non-MCP clients, dashboards, and A2A traffic:

```bash
vesma serve --host 127.0.0.1 --port 8787
```

| Endpoint | Purpose |
|----------|---------|
| `http://127.0.0.1:8787/health` | Liveness probe |
| `http://127.0.0.1:8787/metrics` | Statistics (Prometheus-style) |
| `http://127.0.0.1:8787/docs` | Swagger UI |
| `http://127.0.0.1:8787/v1/sessions` | A2A sessions API (M16) |

> **Security.** The default binds to `127.0.0.1`. Never expose the port without a
> reverse proxy with authentication — see [security.md](../admin/security.md).

When the service supervisor is running (`vesma service run` or the unit), the
HTTP API core is already embedded in it — a separate `vesma serve` is not needed.

Quick check:

```bash
curl -s http://127.0.0.1:8787/health | jq
# {"status":"ok"}
```

---

## Updates

**Update checking — enabled by default, silent.** Vesma asks PyPI "is there a
newer version?" with a single GET of the version manifest (3 s timeout, no
telemetry, nothing is sent), caches the answer for 24 hours in
`<data_dir>/update-check.json` and surfaces it in `vesma stats`, in
`vesma --version` (a stderr line) and as one INFO line at server start.
Offline machines are fine: a failed check serves the cached answer (marked
"stale") and never breaks anything. Turn the check off:

```bash
VESMA_UPDATES_CHECK=off vesma serve      # hard env kill-switch
```

or in `config.yaml` (env equivalent: `VESMA_UPDATES__CHECK_ENABLED=false`):

```yaml
updates:
  check_enabled: false
```

### Update Vesma: `vesma self-update`

> Since the component UX (6.2.0) the application self-update family lives under
> `vesma self-update` — the top-level `update` is now the component-manifest
> verb. Legacy flag forms (`vesma update --yes`, `--check`, …) still work as
> hidden aliases.

**One command updates the whole installation.** `vesma self-update` looks at
what is installed — the pip copy this vesma runs from, the integration pack,
the zcode hooks wrapper, the system profile and `vesma.service` — asks PyPI,
prints a **plan before anything changes** and, in a terminal, asks
`Apply the plan? [y/N]`. It then applies, checks the service's health and
**rolls back by itself** when a check that was fine before the update goes
red after it.

```bash
vesma self-update                   # plan → confirm → apply → health checks
vesma self-update --dry-run          # the plan only, nothing is changed
vesma self-update --yes              # no prompt; includes the system profile (sudo -n)
vesma self-update --yes --scope=user # no prompt; only what your user owns — never elevates
vesma self-update rollback           # back to the state before the last update
vesma self-update check              # report only
vesma self-update apply --to 6.0.0   # low-level: the user CLI alone, pinned
vesma self-update timer install      # weekly automation
```

Exit codes: `0` — up to date or applied (also when only the plan was printed:
no `--yes` and no terminal); `1` — refused, nothing was changed; `2` —
applied, then rolled back automatically; `3` — rollback incomplete, the
report lists every part and the exact commands to run by hand.

> The system-profile leg runs the update through `sudo -n` using the console
> script of **your** user venv — the same trust boundary as the manual ritual
> it replaces; see the note in the
> [CLI reference](cli-reference.md#what-the-system-leg-executes).

Right before the first change the run writes a snapshot
(`~/.local/share/vesma/self-update/snapshot.json`): the version of every part
before and after the update. `vesma self-update rollback` uses it to return to
the previous state. **Limitation:** the system profile is rebuilt from PyPI, so
rolling back an update that touched it needs the network.

The weekly timer (`vesma self-update timer install`) runs
`vesma self-update --yes --scope=user`: no prompt, and it never elevates — the
system profile and the service stay with the operator.
`vesma self-update timer uninstall` / `timer status` remove and inspect the
timer.

`vesma self-update apply` is the **low-level primitive**: it updates the pip
copy this vesma owns — in place for a marked/canonical venv install, via
`pip --user` for a bare user-site install — plus npm best-effort. No plan, no
snapshot, no rollback. Foreign environments and pipx/`uv tool` trees are
refused with the proper update path named. `--to VERSION` pins or rolls back
to a specific version. Every run appends a record to
`~/.local/share/vesma/update-history.json` and removes pre-rebrand legacy
dists (`vesma-memory-server`, `mnemos-memory-server`) from the same
environment. `vesma self-update components` is the update-surface inventory
(local state only, no network; `--json` for scripts).

`apply` and `--scope user` touch only what this vesma owns. Foreign
environments (another product's venv) and tool-manager trees (pipx, `uv tool`)
are refused with exit 1 and zero writes; prod venvs, Go binaries and
containers are never silently updated and only appear in the report (marked
`MANUAL GATE` / `report only`). After an update restart the agent harness /
`vesma serve` to pick up the new version; `vesma.service` is restarted by the
run itself whenever the system profile moved.

The old flag forms (`--check`, `--to`, `--install-timer`, `--uninstall-timer`)
still work as hidden deprecated aliases with a stderr hint — write new
scripts against the commands above.

The timer unit templates live in
[`contrib/vesma-update.service`](../../../contrib/vesma-update.service) /
[`.timer`](../../../contrib/vesma-update.timer) — the file headers explain the
distrobox adaptation (one `distrobox-enter` ExecStart per box) and what is never
updated automatically.

---

## Move to a new machine

Vesma carries no machine-binding state: install on the new machine, export on
the old one, import on the new one. Short checklist:

1. **Stop the service on the old machine before a SQLite export** — the store
   must be quiet: `vesma service stop core`, then `vesma service status` to
   confirm.
2. **Export** on the old machine: `vesma export -o vesma-full.sqlite -f sqlite`
   (formats, filters, encryption — [export-import.md](export-import.md)).
3. **Install** on the new machine — [Installation](#installation).
4. **Import** on the new machine: `vesma import vesma-full.sqlite`. Vectors
   either regenerate from content (JSON) or arrive inside the snapshot
   (SQLite); the export carries the vault — a target with an empty vault gets
   it restored by the import.
5. **Carry by hand** — the export does not include these:
   `~/.vesma/config.yaml` (or your custom `VESMA_CONFIG` path), the
   `~/.config/vesma/env/` secret files (tokens; keep `0600` on the copy), and
   component data dirs under `~/.local/share/vesma/<name>/` if any components
   ran.
6. **Re-deploy the wiring** on the new machine: `vesma integration setup`,
   then `vesma doctor` as the gate.

---

## Cleaning up old installations

Installations from the rebrand and the pre-service-track era leave artifacts
under old names on the machine. Two scenarios below. Before either one, record
the current state: `vesma doctor paths` (where the config points),
`vesma self-update components` (which distributions are installed).

### Scenario A — clean the legacy, keep the database

The database, the vault and the configs **stay in place**. Only the old-name
mechanics are removed. The order matters: bring the surviving install up to
date first, migrate the legacy 5.x store, and only then remove the old-name
mechanics.

**What to keep (do not delete):**

| Path | What it is |
|------|-----------|
| `~/.vesma/` | The engine store (canonical since 6.0.0): `data/vesma.db` (SQLite + vector index), `vault/` (Obsidian mirror), `config.yaml`, `logs/` |
| `~/.mnemos/` | 5.x-era legacy store — **do not delete until migrated**: run `vesma migrate-store --from ~/.mnemos --to ~/.vesma` first ([migration-6-0.md](migration-6-0.md)) |
| `~/.config/vesma/` | Service-layer config: `vesma.yaml`, the `components.d/` manifests, `env/` secret files |
| `~/.local/share/vesma/` | Component data + the engine and component venvs (`venv/`, `venvs/`) — owned by the install flow, never edit by hand |
| `~/.local/state/vesma/` | Logs, the transition journal, the fallback runtime |
| `~/.vesma/cache/` | Cache — regenerable, safe to delete at any moment (recreated on demand; the same tree as the engine store — QA B-9, 2026-12-25: follows HOME consistently, `XDG_CACHE_HOME` no longer routes it) |

**What to remove:**

```bash
# 1. bring the surviving install up to date first — every step below assumes the current vesma
vesma self-update apply

# 2. migrate the legacy 5.x store before touching anything (dry-run is the default;
#    full walkthrough — migration-6-0.md)
vesma migrate-store --from ~/.mnemos --to ~/.vesma           # plan only
vesma migrate-store --from ~/.mnemos --to ~/.vesma --apply   # the real move

# 3. pip distributions under old names (keep one current dist; the list — vesma self-update components)
pip uninstall mnemos-memory-server vesma-memory-server

# 4. legacy vesma-* units (systemd user)
systemctl --user disable --now vesma-*.service 2>/dev/null
rm -i ~/.config/systemd/user/vesma-*.service ~/.config/systemd/user/vesma-*.timer
systemctl --user daemon-reload

# 5. old shell wrappers and old-name launchers
rm -i ~/.local/bin/vesma ~/.local/bin/vesma-*

# 6. old completion scripts (legacy 5.x location; the current ones live in
#    ~/.vesma/completion/ — leave those)
rm -i ~/.mnemos/completion/vesma.*

# 7. legacy venv directories with versions in the name (hand-created — NOT the canonical vesma/venv*)
rm -ri ~/venv-5.x   # example: any manual venv of the old install
```

Then bring what remains up to date:

```bash
vesma migrate-store --from ~/.mnemos --to ~/.vesma --apply
                            # the store must be on 6.x before the gate
                            # (skip if migrated in step 2 above — or no legacy home existed)
vesma completion            # regenerate the current completion scripts
vesma integration update    # refresh the deployed pack
vesma doctor                # the health gate — every check should be green
vesma doctor service        # the service installation against the layout v1 contract
```

### Scenario B — full removal, nothing kept

> ⚠️ **IRREVERSIBLE.** The `~/.vesma/` store (database, vector index, vault,
> logs; a 5.x-era `~/.mnemos/` store is erased with it), the service-layer
> configs and all component data are erased with no way back. If the data
> matters at all — export first:
> `vesma export backup.json` (see [export-import.md](export-import.md)).

```bash
# 1. a proper teardown of the service by the utility (stop + remove unit + artifacts)
vesma service uninstall --all

# 2. remove the update timer
vesma self-update timer uninstall

# 3. remove the behavioral pack from all harnesses (only files carrying the pack's stamp)
vesma integration uninstall

# 4. distributions and the global npm package
pip uninstall vesma vesma-memory-server mnemos-memory-server
npm uninstall -g @vesmaro/vesma 2>/dev/null

# 5. service-layer units, if anything remains
systemctl --user disable --now vesma.service 2>/dev/null
rm -i ~/.config/systemd/user/vesma*.service ~/.config/systemd/user/vesma-update.{service,timer}
systemctl --user daemon-reload

# 6. the data and config directories — everything (~/.mnemos is the 5.x legacy home).
#    Inspect ~/.local/share/vesma BEFORE the blanket removal: step 1 preserved
#    component data dirs there (export first if any is still needed), and the
#    same directory can host homes of SECOND instances (e.g. a LAN store at
#    ~/.local/share/vesma/lan) that belong to another installation — keep those.
rm -ri ~/.vesma ~/.mnemos ~/.config/vesma ~/.local/state/vesma ~/.cache/vesma
ls ~/.local/share/vesma           # operator data or a foreign instance home inside?
rm -ri ~/.local/share/vesma/venv ~/.local/share/vesma/venvs   # this install's trees
# nothing left to keep → finish it: rm -ri ~/.local/share/vesma

# 7. launchers and completion scripts
rm -i ~/.local/bin/vesma ~/.local/bin/vesma-*
rm -i ~/.vesma/completion/vesma.* ~/.mnemos/completion/vesma.* ~/.config/fish/completions/vesma.fish
```

Steps 1–3 go through the utility because only it knows the full list of its own
artifacts; the manual directory removal is for leftovers of an already-gutted
install.

---

## The legacy layer: how to recognize an old installation

Signs of a legacy deployment (pre-service-track):

| Sign | Where to look |
|------|---------------|
| venv directories with versions in the name (`venv-5.x`, `venv-4.3`), hand-created | home directory, `~/venv*`, paths from old units |
| `vesma-*.service` / `vesma-*.timer` units in systemd user | `ls ~/.config/systemd/user/` |
| shell wrappers `vesma-*-unit.sh`, launchers `vesma`, `vesma-train` | `ls ~/.local/bin/` |
| configs under old names in `~/.config` outside `vesma/` | `ls ~/.config/` |
| a token env file outside the canonical location | the `env_file` path in old manifests/units |
| logs in three places (journald + scattered files + the data dir) | old units, `~/.mnemos/logs/` |

The migration table (canon — layout v1, §9): the single migration entry point is
the **install flow** (`vesma service install`); hand-moving units and scripts is
not supported.

| Legacy | Canonical (layout v1) | Note |
|--------|----------------------|------|
| legacy configs under old names in `~/.config` | `~/.config/vesma/vesma.yaml` (the general config) + `~/.config/vesma/components.d/<name>.yaml` (per component) | the legacy name is not preserved: content is triaged by purpose |
| scattered file logs ("logs in 3 places") | journald (systemd) / `~/.local/state/vesma/logs/<name>/` (non-systemd) | one place per mode; old files are archived by the operator and not continued |
| a legacy token env file outside the canonical paths | `~/.config/vesma/env/<name>.env` (`0600`, fail-closed loading) | rotate the token when moving it |
| data of the old deployment under test names | `~/.local/share/vesma/<name>/` | renaming is a separate engine wave |
| legacy venv directories with versions in the name | `~/.local/share/vesma/venvs/<name>/` | one venv per python unit; recreated from the lock file, not moved |
| artifacts of the retired orchestrator | discarded (not migrated) | — |
| ad-hoc launchers (nohup scripts, shell wrappers) | discarded (not migrated) | launching = the supervisor driven by manifests |

Migration order: 1) inventory — `vesma doctor service` (DR-01…DR-13 + the list
of legacy paths) → 2) `vesma service install` creates the manifests / env files /
venvs, data moves with owner and rights → 3) a green component conformance →
4) discard the legacy mechanisms (disable + stop the old units, scenario A above).

---

## Migrating from legacy ai-brain

If you have an old `ai-brain` installation (`~/.ai-brain/ai_brain.db` +
`~/brain-vault/`), Vesma imports it in one command. Dry-run first:

```bash
vesma migrate from-ai-brain --dry-run
```

Read the summary, then run it for real:

```bash
vesma migrate from-ai-brain
```

The migrator translates legacy source types, fixes the tag contract
(`project:legacy`, `agent:unknown`, `vesma:legacy`), preserves entry statuses
and moves the `content_ru` / `content_en` columns into `metadata` (no data
loss). For non-standard locations use `--source PATH` and `--vault PATH`.

---

## Configuration

Vesma reads `config.yaml` from the current directory or `~/.vesma/config.yaml`
(override: `VESMA_CONFIG`; the 5.x legacy location was `~/.mnemos/config.yaml`).
The full schema is in [config.example.yaml](../../../config.example.yaml). The most useful knobs:

| Setting | Default | Purpose |
|---------|---------|---------|
| `vesma.data_dir` | `~/.vesma/data` | SQLite store + vector index |
| `vesma.vault_path` | `~/.vesma/vault` | Obsidian mirror |
| `vesma.strict_tag_contract` | `true` | Enforce the tag contract (`false` — legacy imports only) |
| `embedding.provider` | `nano` | `nano` (vesma-embed-v1, bundled) / `onnx` / `ollama` / `sentence-transformers` |
| `search.hybrid_alpha` | `0.5` | Vector leg weight in RRF (0.0 = pure FTS, 1.0 = pure vector) |
| `search.recency_half_life_days` | `30` | Freshness in ranking: a row this old keeps half its score (`0` = date-blind ranking, the old behavior) |
| `api.host` / `api.port` | `127.0.0.1` / `8787` | Defaults for `vesma serve` |
| `llm.provider` / `llm.model` | `ollama` / `qwen2.5:3b` | Pipeline synthesis and the context filter |

Every one of them is overridden by environment variables (`VESMA_*`, `__` is the
nesting separator). The legacy spellings — `VESMARO_*` (5.0–5.2) and `MNEMOS_*`
(4.x) — are no longer read as of 6.0.0:

```bash
VESMA_SEARCH__HYBRID_ALPHA=0.7 vesma search "deployment"
```

### Logging

Vesma writes logs to `~/.vesma/logs/vesma.log` by default (rotation, 10 MB × 3 files):

```yaml
logging:
  level: INFO                    # DEBUG | INFO | WARNING | ERROR
  log_file: ~/.vesma/logs/vesma.log
  max_file_size_mb: 10
  backup_count: 3
```

CLI: `vesma --verbose serve` for DEBUG level, `vesma serve --log-file /path/to/log`
to override the path. Service component logs live separately — see
[Service](#service-vesma-service).

---

## Troubleshooting

### The `vesma` command is not found

If you installed with plain `pip` into a venv — the venv must be activated. Prefer
an isolated install (`uv tool` / `pipx`) — it puts `vesma` on `PATH` in every
shell (`~/.local/bin`; add the directory to `PATH` if your distribution does not
do it).

### `pip install vesma` fails with `externally-managed-environment`

The distribution's Python is PEP 668-protected: a system-wide `pip install` is
refused on stock Debian / Ubuntu / Fedora. Do not reach for
`--break-system-packages` — install isolated instead: `uv tool install vesma` /
`pipx install vesma` (both keep their own environment), or run the
[container](../admin/runbooks/container-deployment.md). Alpine / musl is a
different wall: `onnxruntime` has no musllinux wheels, so there the container is
the only path.

### `vesma mcp-server` crashes with an `mcp` import error

The install is broken or a foreign `mcp` 1.x landed on top of the core SDK:
`pip install --force-reinstall vesma` (the SDK has been a core dependency since
4.1.0 — ADR-0023; after reinstall the transport is confirmed by `vesma doctor`).

### `vesma service …` client verbs answer "control socket does not exist"

The supervisor is not running. Start `vesma service run` (foreground) or the unit
(`systemctl --user start vesma.service`), then retry. Installation diagnostics —
`vesma doctor service`.

### Search returns only "raw" entries

Under the default `immediate` visibility policy a fresh add is stored
`published` right away, so "only raw" points at one of two causes. (1) The
`curated` policy is active (`VESMA_VESMA__VISIBILITY=curated`): entries sit
`raw` until the refine cycle publishes them — let the pipeline run
(`vesma processor start` in a CLI-only deployment) or set `status: "published"`
when creating via the HTTP API. (2) The content was refused by the ingest gate
(danger detectors + secret scan): refusals are stored `raw` and invisible by
design — inspect, fix, re-add. Search includes `raw` entries by default;
`vesma search --published-only` shows only the refined knowledge.

### `vesma self-update` refuses: "the self-update snapshot records another installation"

The snapshot file (`~/.local/share/vesma/self-update/snapshot.json`) records the
console script of the installation that last updated this machine. When it
points at a DIFFERENT binary than the `vesma` you are running (a leftover from a
parallel install), self-update refuses — one installation's snapshot must never
drive another one's system leg. The refusal exits `1` BEFORE anything runs:
nothing changed, nothing was recorded (refusals add no `update-history.json`
entry). Move the snapshot file away and re-run.

### `sqlite3.OperationalError: database is locked`

Another `vesma` process (CLI, MCP or HTTP) holds the write lock. SQLite uses
WAL mode, but there is one writer at a time. Close the other process or wait for
its transaction to commit (the default timeout is 5 s). For multi-harness
installations give each harness its own data dir — see the "one owner per store"
note in the [integration guide](integration-guide.md).

### The MCP server runs, but the tools do not appear in the harness

1. Check that the harness config parses (valid JSONC / TOML, no trailing commas).
2. Restart the harness after any config change.
3. Do not edit the config by hand — redeploy with the utility: `vesma integration setup`
   (idempotent, refreshes stale files), then restart the harness again.
4. Probe the wire directly: `printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"0.0.0"}}}\n' | vesma mcp-server` — a JSON-RPC reply with `"serverInfo":{"name":"vesma"...}` means the server side is fine.
5. Run `vesma doctor` — the MCP transport and registration checks point at the broken link; `vesma doctor fix` repairs the WARN level.

---

## Where to go next

| If you want to… | Read |
|-----------------|------|
| Connect a specific harness (VS Code, Claude Code, Cursor, OpenCode, Codex, Windsurf, pi, Hermes…) | [Connect Vesma to any harness](../../../integrations/mcp-presets.md) |
| Deploy the behavioral pack (instructions / skills / prompts / agent wiring) | [integration-guide.md](integration-guide.md) |
| Understand the service layer: manifests, supervisor, control socket | [architecture overview](../architecture/overview.md) |
| See every CLI subcommand | [cli-reference.md](cli-reference.md) |
| See every MCP tool | [mcp-tools.md](mcp-tools.md) |
| See every HTTP endpoint | [http-api.md](http-api.md) |
| Have the engine index THIS repository's code graph for code search — it indexes itself (the `auto_index` config block: auto-register + auto-reindex) | [project-graph.md](project-graph.md) |
| Read the tag schema | [tag-contract.md](tag-contract.md) |
| Dive into the project graph (symbol search, call tracing, auto-indexing) | [project-graph.md](project-graph.md) |
| Perform an operational task | [admin/runbooks/install.md](../admin/runbooks/install.md) |
| Review the security boundaries | [security.md](../admin/security.md) |
| Learn why a decision was made | [project/adr/](../../project/adr/) |

---

_Last updated: 2026-12-25 (release 6.24.1)
