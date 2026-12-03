# Contributing to Vesma

Thanks for thinking about contributing. This page is the whole contract: how to set up a dev
environment, how changes flow to `main`, and the gate every change must pass. For the product
itself, start at the [README](README.md) and the [docs](docs/README.md).

**🌐 Language / Язык:** English · [Русский](CONTRIBUTING.ru.md)

---

## Development setup

```bash
git clone https://github.com/vesmaro/vesma.git
cd vesma
uv sync --extra dev
source .venv/bin/activate
vesma --help        # sanity check
```

- Python **3.11+** (`uv` recommended; plain `python -m venv` works too).
- **`uv sync --extra dev` is the canonical bootstrap** — it builds the
  environment strictly from `uv.lock`. This is MANDATORY for release
  worktrees. Do NOT use `uv pip install -e ".[dev]"`: it re-resolves
  fresh and ignores the lockfile — on the 5.5.0 release train it
  silently pulled onnxruntime 1.30 (latest) instead of the locked 1.27.0,
  broke the benchmark pin (B1) and drifted the cosine invariant by
  5.4e-4. Deliberate dependency changes go through the
  [dependency-updates runbook](docs/en/admin/runbooks/dependency-updates.md)
  and re-lock `uv.lock` in a reviewed PR.
- `[dev]` brings the quality-gate toolchain. The MCP SDK is a core dependency (ADR-0023); the `[mcp]` extra remains as an empty compatibility alias.
- External LLM providers are separate extras (`ollama`, `openai`, `anthropic`, `gemini`) — install
  only what you exercise.
- **Platform support**: Linux (primary) and macOS are supported; the service
  runtime (`vesma service run`, systemd units, journald, SO_PEERCRED) and the
  test modules exercising it are Linux-only. BSD is NOT supported — core deps
  (`onnxruntime`, `tokenizers`) ship no BSD wheels. Windows is secondary and
  has known blockers (see the portability audit in the repo docs).

## The quality gate

```bash
make verify
```

One command, the full gate — the same composition the release pipeline trusts:

| Step | Tool | What it checks |
|------|------|----------------|
| 1 | `ruff format --check` + `ruff check` | Formatting and lint |
| 2 | `mypy --strict` | Type correctness |
| 3 | `pytest` | The test suite (2300+ tests) |
| 4 | `bandit` + `pip-audit` | Security lint + dependency CVE scan |
| 5 | `bench-s1` | The ADR-0020 quality gate (corridors + invariants vs the baseline) |
| 6 | `vesma doctor` | Health checks (warnings are non-blocking in CI-like environments) |
| 7 | version guard | `VERSION` and `pyproject.toml` agree |

If it's green, the change is good to ship. If `pip-audit` flags a pinned CVE, follow the
[dependency-updates runbook](docs/en/admin/runbooks/dependency-updates.md).

### Suite discipline

- **Run suites with the default `TMPDIR` (`/tmp`) — do not override it.** AF_UNIX socket
  paths must fit into 107 bytes; a long custom `TMPDIR` makes the socket tests fail.
- **Sandbox e2e tests (parity, the CodeMode battery) need the pinned runtime** — deno 2.9.8,
  binary sha256 `368bca08…1dbda7` — via `VESMA_CODEMODE_DENO_PATH` (or the binary at
  `.scratch/codemode/deno/deno`). Without it those legs skip honestly: a green suite without
  them is green, but the sandbox was not exercised.
- **Do not keep heavy persistent artifacts in a container's `/tmp`.** fuse-overlayfs degrades
  under that I/O; the signature is ENOENT on binaries that exist and empty records — the
  recovery is a machine reboot, not a rerun.

## Git workflow

```
feat/*  →  dev-<stage>  →  release/X.Y.Z  →  main
```

- `main` accepts **only** `release/*` and `hotfix/*` PRs.
- Conventional Commits are required (`feat(scope): …`, `fix: …`, `docs: …`).
- Run `make verify` before opening a PR.
- Breaking or model-footprint changes need a release-window card from the release manager
  **before** merge (see [ADR-0022](docs/project/adr/0022-licensing-foundation.md) context and
  the [release versioning policy](docs/project/dev-plan.md) in `docs/project/dev-plan.md`).

## Documentation conventions

- **Docs reflect code.** Every command, flag, config key, endpoint, and path in `docs/` must match
  the source; if the code changed, the docs change in the same PR.
- **EN and RU are synchronous.** Every user-facing page exists in `docs/en/` and `docs/ru/`; edit
  both in the same wave. `README.md` and `README.ru.md` are full mirrors — preserve the
  `<!-- version:… -->` marker blocks (the release pipeline rewrites versions inside them).
- Frozen history: `docs/project/` (ADRs, reports, milestones) is not kept "current" — do not
  restate it, reference it.
- **CHANGELOG entries target `[Unreleased]` only.** A wave's entries are never written directly
  into an already-released version section, and released sections are never silently rewritten —
  a correction is an explicit relocation with a dated correction marker (see the "Corrected
  2026-10-03" subsection of [5.4.0] in [CHANGELOG.md](CHANGELOG.md)).

## Where things live

| Path | What |
|------|------|
| `src/vesma/` | The server: core, CLI, MCP, HTTP API, storage |
| `tests/` | The suite (unit + integration + golden baselines) |
| `integrations/` | The behavioral pack: targets, instructions, skills, prompts, presets, the pi bridge |
| `benchmarks/` | The ADR-0020 stands (S1–S4) and baselines |
| `training/` | The nano-model training stack (never ships in the wheel) |
| `docs/` | EN + RU documentation set |
| [PLAN.md](PLAN.md) | The roadmap · [docs/project/adr/](docs/project/adr/) — decision records |

## Reporting issues

Open a [GitHub issue](https://github.com/vesmaro/vesma/issues) with the command you ran, the
exact output, and your `vesma doctor` report (mask anything that looks like a secret — the
issue tracker is public).

## Release pipeline

Release automation (image build, multi-channel publishing, version stamps) is an internal
operations pipeline — see [docs/en/dev/release-pipeline.md](docs/en/dev/release-pipeline.md).
Contributors do not need it: releases are cut from `main` by the maintainers.

### Zcode plugin (marketplace channel)

The zcode plugin (marketplace `korrnals-community`, repo `Korrnals/zcode-plugins`) is a release-surface
channel of the same family as PyPI/npm/ghcr: when `integrations/skills/` changed in the train, publish
with `scripts/publish-plugin.sh --publish` — it syncs the skills into `plugins/vesma/`, bumps the
version in BOTH locations (`marketplace.json` and `plugins/vesma/.zcode-plugin/plugin.json`), commits
as `Korrnals` and verifies the push. Run `scripts/publish-plugin.sh --check` first — the read-only
pre-flight drift gate against the live marketplace clone. The version-bump decision (minor for new
skills, patch otherwise) and the push belong to the release role — the same GWS monopoly as every
other channel; the script itself never handles credentials.
