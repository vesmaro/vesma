# Runbook: Dependency Updates & CVE Reminder

**🌐 Language / Язык:** English · [Русский](../../../ru/admin/runbooks/dependency-updates.md)

## Why this exists

Historically this runbook tracked the ignored `CVE-2026-45829` in `chromadb` (no upstream fix).
Since NM-1c (ADR-0021) chromadb is **removed from the runtime** — replaced by the bundled
`vesma-embed-v1` local model — and its CVEs left with it. The runbook stays for what is still
true: the direct-pin policy for vulnerable transitives and the weekly audit check.

## Pinning policy (M15.5.1)

Vesma uses **direct pins** for vulnerable transitives rather than bumping parent packages:

- **`aiohttp>=3.14.3,<4.0`** — direct pin. Originally pulled in transitively by
  `chromadb → kubernetes` (historical: chromadb is gone); the floor was raised
  to 3.14.3 (#267): PYSEC-2026-3546/3547 are fixed in 3.14.2, PYSEC-2026-3545
  in 3.14.3, so 3.14.3 covers all three on top of the older CVE pack
  (34993, 47265, 50269, 54273-54280). The pin stays because vulnerable
  aiohttp versions are still reachable via `fastapi`/`uvicorn`. Pinning the
  safe minor directly is smaller-blast-radius than bumping a parent package.

- **`starlette>=1.3.0,<2.0`** — direct pin, fixes CVE-2026-48817, 48818, 54282, 54283.
  Pulled in transitively by `fastapi`. Same rationale.

- **M15.5.2 pin family** (`pyproject.toml`): `pyjwt>=2.15.0`
  (PYSEC-2026-120/175-179 fixed in 2.13.0, 4140-4152 in 2.14.0, 4141 in 2.15.0;
  PYSEC-2026-4146 does not fire on the locked pyjwt 2.15.1 — probed 2026-12-14,
  the stale ignore was dropped; the #476 no-fix policy applies if it re-fires),
  `urllib3>=2.8.0`, `python-dotenv>=1.2.2`, `idna>=3.15`, `pygments>=2.20.0`.

- **`pip`** — a tool, not a project dep (not in `pyproject.toml`): upgrade via
  `pip install --upgrade pip` after venv recreate. The current graph ships
  26.2.x, which covers PYSEC-2026-196 and later.

- **`chromadb`** — removed from the runtime in NM-1c (ADR-0021): the bundled `vesma-embed-v1`
  model runs on `onnxruntime` directly. Nothing to bump anymore; kept here as decision history.

When adding a new pin: include a one-line comment in `pyproject.toml` with the CVE id and
the fix version, as in the entries above. Pins must use a range with an upper bound
(`<4.0`, `<2.0`) to prevent accidental major-version drift.

## Weekly quick check

```bash
cd /path/to/vesma   # repo root
source .venv/bin/activate
make security
```

Expected outcomes:
- Clean `pip-audit` → nothing to do.
- A new CVE in a transitive → add a direct pin per the policy above (or bump the parent
  when the fixed release is the parent itself).

> **The MCP floor leg is a second, ignore-free audit surface** (ADR-0055 W1,
> amended 2026-12-14): `make ci-floor` runs `pip-audit` on the mcp==2.2.0
> floor profile with ZERO ignore flags — it must stay CLEAN. Never apply
> the "add an ignore" guidance (see "Advisory-ignore policy" below) to the floor leg: an advisory with an
> available fix moves the floor instead (owner directive; see the ADR-0055
> amendment and the five-CVE rationale). Only a NO-fix advisory (the
> PYSEC-2026-4146 pyjwt class, #476) may ever take a tracked ignore — and
> since the 2026-12-14 drop (cascade S2-4: the advisory does not fire on
> the locked pyjwt 2.15.1) NO ignore exists in any audit surface; if one
> re-fires on the lock profile, a tracked no-fix ignore (#476 pattern)
> may live in `make security`. A NO-fix advisory on the FLOOR profile
> itself (the mcp-floor leg) has no ignore remedy: the leg goes
> loud-red BY DESIGN and the answer is the ADR-0055 revisit trigger
> (committee decides a floor move). The
> `mcp` floor lives in the pin families: `mcp>=2.2,<3.0` since 2026-12-14.

## Full dependency refresh

```bash
cd /path/to/vesma   # repo root
source .venv/bin/activate
make update-deps
```

Then run full project checks:

```bash
make verify
```

## Advisory-ignore policy (post 2026-12-14 drop)

All audit surfaces (`make security`, ci.yml verify, local-ci.sh, the
`mcp-floor` leg) run **zero ignore flags** since the cascade S2-4 drop
(2026-12-14): the advisory DB does not return PYSEC-2026-4146 for the
locked pyjwt 2.15.1 (probed), and chromadb left the runtime in NM-1c.
The standing rules:

- An advisory WITH an available fix → move the dependency/pin, never an
  ignore (owner directive).
- A NO-fix advisory re-firing on the lock profile → re-add ONE tracked
  `--ignore-vuln` flag to `make security` AND ci.yml verify AND
  local-ci.sh together (all three must stay uniform), with the #476-style
  tracking comment and a drop condition.
- The floor leg NEVER takes an ignore — it must audit CLEAN. A no-fix
  advisory on the floor profile itself is answered ONLY by the ADR-0055
  revisit trigger (committee decides a floor move); the tracked-ignore
  pattern in `scripts/ci-floor.sh`'s header applies to the lock-profile
  surfaces alone.

Run `make verify` after any change to the audit posture.

## Operational policy

- Keep an ignore only while upstream has no fix.
- Keep the reminder enabled while an ignore exists.
- Remove both ignore + reminder in one commit after upgrade.
