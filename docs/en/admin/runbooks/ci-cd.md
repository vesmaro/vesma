# CI/CD Runbook

**🌐 Language / Язык:** English · [Русский](../../../ru/admin/runbooks/ci-cd.md)

> **Scope**: How to operate, debug, and extend the CI pipeline for Vesma.
> Source of truth: [`.github/workflows/ci.yml`](../../../../.github/workflows/ci.yml).
> **Status (current reality):** GitHub Actions fires again — the historical
> billing lock (#117) was lifted; the 6.22.0 release gate proved a green
> run (run 49187373639; three green legs incl. the `mcp-floor` leg — the
> leg shipped inside 6.22.0). The
> local scripts (`make local-ci` /
> `scripts/local-ci.sh`, `make ci-floor`, `scripts/pypi-publish.sh`) remain
> the offline fallback and the byte-for-byte local replicas of the jobs.

---

## Pipeline overview

The CI workflow (`.github/workflows/ci.yml`) runs on every push to `main`,
every pull request targeting `main`, and on a weekly drift check (Monday
06:00 UTC). It has three jobs:

| Job | Runner | Purpose |
|---|---|---|
| `verify` | `ubuntu-latest`, Python 3.11 / 3.12 / 3.13 matrix | Lint + format + mypy + bandit + pip-audit + pytest + coverage |
| `mcp-floor` | `ubuntu-latest`, Python 3.12, one leg | MCP SDK floor leg (ADR-0055 W1): `make ci-floor` — mcp pinned to 2.2.0, consistency guard, targeted MCP suite, clean pip-audit |
| `build-container` | `ubuntu-latest` (rootless buildah) | Smoke-test the `Containerfile` builds and the canonical CLI works in-image (`vesma --help`) |

The `verify` job is the intended **required status check** for `main` (see
[Branch protection](#branch-protection)); `local-ci.sh` remains the offline
fallback and a fast pre-push sanity check.

---

## Local validation

Run the same gates locally before pushing to save CI minutes:

```bash
cd /path/to/vesma   # repo root
source .venv/bin/activate

ruff check src/ tests/                                # lint
ruff format --check src/ tests/                       # format
mypy --strict src/vesma/                             # types
bandit -r src/ -f json -o bandit-report.json          # security (static)
pip-audit   # security (deps) — zero ignore flags, uniform with ci.yml/local-ci.sh (cascade S2-4 drop, 2026-12-14)
pytest tests/ -q --tb=short                           # tests
pytest --cov=src/vesma --cov-fail-under=80 --cov-report=term-missing tests/ -q   # coverage gate
```

The single-shot equivalent:

```bash
make verify
```

If the local gate is green, the CI gate will be green. If CI is red and
local is green, the difference is almost always **environment** — Python
patch version, OS libs (e.g. sqlite), or pip resolver behavior.

---

## Reproducing CI locally

**The primary local path is `scripts/local-ci.sh`** (`make local-ci` /
`make local-ci-build`): a byte-for-byte replica of the ci.yml `verify` job —
lint, format, mypy, bandit, pip-audit (zero ignore flags, uniform with CI), pytest, the coverage gate — plus a local doctor step, and it does not run ci.yml's rebrand residue gate (run scripts/residue-check.sh separately); `--build` adds the release.yml wheel/sdist build.
It remains the offline fallback and a fast pre-push sanity check now that
Actions fire again.

The **`mcp-floor` job replicates locally through `make ci-floor`**: a
throwaway `.venv-floor` (py3.12), mcp pinned to the declared floor
(2.2.0), the `uv pip check` consistency guard, the AST-targeted MCP
surface and a pip-audit that must come back CLEAN (ADR-0055 W1).

A local image build with smoke (what the `build-container` job does — the
canonical `vesma --help` smoke inside the image):

```bash
buildah bud -t vesma:test .
buildah from --name vesma-test vesma:test
buildah run vesma-test -- vesma --help
```

[`act`](https://github.com/nektos/act) is the alternative for running the
workflow file in Docker; for quick local runs the two scripts above plus
the buildah snippet cover every job.

---

## Branch protection

> The required status check below is what makes PR merges wait for green
> CI (an unprotected `main` would let a train merge over red WIP);
> merge discipline stays locally enforced too (`make local-ci` +
> `make ci-floor` before every push, TL re-run before merge).

> ⚠️ This is **not** enforced by the workflow — it must be set via the
> GitHub repository settings (Settings → Branches → Branch protection
> rules → `main`).

Recommended settings for `main`:

| Setting | Value |
|---|---|
| Require a pull request before merging | ✅ |
| Required approving reviews | **1** |
| Dismiss stale pull request approvals when new commits are pushed | ✅ |
| Require review from Code Owners | ❌ (no `CODEOWNERS` yet) |
| Require status checks to pass before merging | ✅ |
| Require branches to be up to date before merging | ✅ |
| Required status checks | `Lint + Test + Type + Security (Python 3.12)` + `MCP SDK floor leg` |
| Require conversation resolution before merging | ✅ |
| Require signed commits | ❌ (too friction for now) |
| Require linear history | ❌ (the merge discipline is `--no-ff` — merge commits are the house form) |
| Include administrators | ✅ |

The required status checks are the **middle** matrix entry
(`Python 3.12`) on purpose — it's the version we develop against and
the one Codecov uploads from — plus the **`mcp-floor` leg** (ADR-0055
W1): the floor proof is exactly the enforcement the floor policy
depends on, so a red floor leg must block the merge, not just the
later release gate. The remaining matrix entries stay informational
on PRs; NOTE that every job still gates the release train through the
G5 CI gate (a red `build-container` or `mcp-floor` fails the whole
release run), so "informational" applies to merges only.

To apply via the GitHub UI: Settings → Branches → Add rule → branch
pattern `main` → enable the above. The Terraform equivalent is in
the platform repo (out of scope for this slice).

### Why we don't enforce all three Python versions

Enforcing all three matrix versions as required checks would block
merges whenever one of them breaks for a reason that doesn't affect
production (3.12 is the `Containerfile` baseline and the version we
ship). The other two matrix entries surface as red ❌ on the PR — we
treat a 3.11 or 3.13 regression as a release blocker and fix it
before the next release, but we don't block day-to-day work on it.

---

## Coverage

- Threshold: **80%** (`--cov-fail-under=80`).
- Uploaded to Codecov only on Python 3.12 to avoid three duplicate
  uploads per run.
- Codecov is optional — the action fails gracefully if
  `CODECOV_TOKEN` is unset (`fail_ci_if_error: false`).

### Why the gate is at 80% (not 100%)

The remaining gap is concentrated in:

1. `src/vesma/llm/*.py` — provider adapters with thin pass-through
   to vendor SDKs (anthropic / openai / gemini / ollama). High
   coupling to vendor HTTP error shapes makes a real e2e test
   expensive.
2. `src/vesma/watchers/` — filesystem event handlers; covered by
   unit tests but not by in-process end-to-end flows.
3. `src/vesma/auto_collect.py` — the auto-collect cron path is
   exercised manually, not in CI.

Each of these has a follow-up issue. Until they're closed, the
80% gate is the deliberate floor.

---

## Dependabot

Configuration: [`.github/dependabot.yml`](../../../../.github/dependabot.yml).

| Ecosystem | Schedule | PR limit | Labels |
|---|---|---|---|
| `pip` | Weekly, Monday 06:00 UTC | 5 | `dependencies`, `security` |
| `github-actions` | Weekly, Monday | 5 | `ci`, `dependencies` |

Patch + minor updates are grouped into a single PR per run to reduce
reviewer load. Major-version updates are intentionally excluded for
`aiohttp` and `starlette` — those pins exist to close transitive CVEs
([ADR-0008](../../../project/adr/0008-sql-injection-via-fstring.md) family) and
require the runbook in
[`dependency-updates.md`](dependency-updates.md) to bump safely.

If Dependabot opens a PR that violates the pinned-version policy in
`pyproject.toml` (e.g. tries to push `aiohttp` past `4.0`), close it
and re-bump manually per the dependency-updates runbook.

---

## Container build job

> The local equivalent (`buildah bud` + smoke) is shown in
> [Reproducing CI locally](#reproducing-ci-locally).

The `build-container` job uses `buildah` (rootless, no daemon) instead
of Docker to avoid the privileged-container requirement on GitHub-hosted
runners. Steps:

1. `apt-get install buildah`
2. `buildah bud -t vesma:test .` — builds the `Containerfile`
3. `buildah from --name vesma-test vesma:test` — starts a container
4. `buildah run vesma-test -- vesma --help` — smoke test (plus Python version printout)

> The smoke step runs the CLI (plus a Python version print) inside
> the built image, so it validates the CLI entrypoint, not just the base image
> (`vesma` — the one canonical CLI since 6.0; the rebrand-era dual entry points are gone).

If the container job fails, inspect the log for:

- **Layer-cache busts on `pip install`** — usually a transient PyPI
  issue. Re-run the job.
- **`buildah bud` permission errors** — happens on the
  `ubuntu-22.04` runner image once in a while; the `ubuntu-latest`
  pin avoids this in 99% of runs. If persistent, switch the runner
  to `ubuntu-24.04` explicitly.

---

## Debugging failed runs

> Failures surface in the Actions UI AND locally: re-run the failing
> gate from `scripts/local-ci.sh` (verify), `make ci-floor` (the floor
> leg) and read the terminal output.

1. Open the failed run on GitHub Actions.
2. Find the step that failed. Each step's log is collapsible —
   expand it.
3. The most useful steps when something flakes:
   - `Security (pip-audit)` — `pip-audit` is sensitive to advisory
     DB freshness. If the only failure is a NEW CVE, check the
     `pyproject.toml` pins and the dependency-updates runbook.
   - `Test (pytest)` — scroll up; the assertion is usually a few
     hundred lines above the summary.
   - `Coverage check` — if the only failure is the threshold, look
     at the `term-missing` report in the same step. It lists which
     lines aren't covered.

### Re-running a job

Use the **"Re-run jobs"** button in the GitHub UI. If the failure
was a flake (network, transient), this is the right button. If the
failure is real, fix the code first — never re-run as a substitute
for fixing.

### Downloading artifacts

The `bandit-report-pyX.Y` artifact is uploaded **only on failure**.
Download it from the run summary page → Artifacts section. The
artifact retention is 7 days.

---

## Adding a new step to the `verify` job

Edit `.github/workflows/ci.yml`. The new step goes after the existing
lint/format/type/security block and before the test step. The
convention:

1. Use `source .venv/bin/activate &&` so the step runs in the
   project venv (uv-installed deps live there; the venv is created by the
   `uv sync` install step (deps-first → gen-proto → project install,
   kept in lockstep with scripts/ci-floor.sh) — install flow only, no
   manual venvs).
2. pip caching is already enabled on the `setup-python` step
   (`cache: pip`). The workflow pins ruff (`ruff>=0.15,<0.16`) to match
   the local `make verify`, so adding a tool means editing the
   `[project.optional-dependencies].dev` extras plus, if needed, a
   synced CI-side pin.
3. If the step produces a report (like `bandit-report.json`), upload
   it as an artifact with the `if: failure()` guard so the artifact
   only appears on failure.

After editing, validate locally:

```bash
python -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml'))"
```

Then push to a feature branch and confirm the green check on a draft PR
before merging; `make local-ci` remains the offline gate that proves the
workflow file still parses and the steps still pass.

---

## Out of scope (today)

- **CD / deploy** — the release pipeline lives in
  [`.github/workflows/release.yml`](../../../../.github/workflows/release.yml):
  a `v*.*.*` tag is supposed to build the wheel/sdist, the GitHub Release
  and the `ghcr.io/vesmaro/vesma:$VERSION` + `:latest` image (registry
  corrected from the pre-rebrand `korrnals` name); the `release-complete`
  job fails the run unless every piece lands. The release train is the
  local one: `scripts/pypi-publish.sh --publish`
  with its mandatory image phase (`scripts/image-publish.sh`; see
  [`pypi-publish.md`](pypi-publish.md), "Container image"), and, since the
  owner directive 2026-12-14, its CI gate — the train departs only with a
  completed, successful CI run on the release commit (no bypass; see
  [`pypi-publish.md`](pypi-publish.md), "Gates", G5), while
  `scripts/local-release.sh` is the deprecated fallback.
  Container use is covered by [`container-deployment.md`](container-deployment.md).
- **Self-hosted runner** — not needed at this scale. GitHub-hosted
  `ubuntu-latest` is fast enough and the concurrency group keeps
  costs in check.
- **Matrix on OS** — Debian/Ubuntu only. The project doesn't target
  Windows or macOS, so no `runs-on:` matrix is needed.
- **Codecov dashboard gating** — the 80% floor is enforced by
  `pytest --cov-fail-under`, not by Codecov's status check. This
  keeps the gate working even if the Codecov token is missing.
