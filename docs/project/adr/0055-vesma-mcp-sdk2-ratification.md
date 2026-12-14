# ADR-0055: Ratification of MCP SDK 2.x for vesma-server

- **Status:** Accepted (conditional) — 2026-12-14 (Architectural Committee verdict "MCP SDK 2.x for vesma-server — ACCEPT conditional"). Closure criterion: the W1 CI-floor leg green, the store-correction records published, and the owner's decision on the CR-058 cross-project gate recorded (decision given and executed the same day). **Amended 2026-12-14 by the owner's directive: the floor is raised to `mcp>=2.2,<3.0` — see [Amendment](#amendment-2026-12-14-the-floor-moves-to-22).**
- **Implementation:** hardening package W1–W2 **executed 2026-12-14** (PR #539, merge `c18b1c0` + the cascade fix wave); W3 (store correction) executed 2026-12-14; W4 executed 2026-12-14 by the owner's word — correction `da32ff68` published in project `gcw` (direct SendToSession to the fleet session was rejected by the harness trust layer; delivery completed via the store channel).
- **Number:** `0055` reserved against `origin/main` `89ba9853` (max existing ADR-0054; no race, verified 2026-12-14)
- **Participants:** Tech Lead (chair, specialist `tech-lead`), Product Architect, Senior Security Engineer, Senior System Engineer.

## Context

The question originally posed to the committee — "should vesma migrate to MCP SDK 2.x?" — was refuted by facts: the migration happened long ago and runs in production. The historical record:

- **Incident #185** (mnemos era): pip resolved `mcp` 2.1.1 against v1 decorator-style code — stdio transport died silently. The response was the port to the constructor API (`on_list_tools` / `on_call_tool`), the dependency floor `mcp>=2.0,<3.0`, and a fail-loud doctor check.
- **ADR-0023** (committee, 2026-09-06): the SDK moved into core dependencies, bound by the import isolation guard plus pip-audit/SBOM coverage.
- **ADR-0050 W1**: the same 2.x surface carries the streamable HTTP `/mcp` leg — Bearer mandatory, stateless.

State as of 2026-12-14: `uv.lock` pins `mcp` 2.3.0 and `mcp-types` 2.3.0; the guard test checks a 42-tool contract plus a real-SDK handshake probe; live production 6.19.1 runs on this code.

The risk that triggered this ADR: the false fact "vesma v1 low-level" circulated in the coordination store (card `d3f1b582`, project `gcw`) and could drive a re-migration on top of live production — a repeat of the incident #185 class.

## Decision

Two nodes.

### 1. Ratify the status quo as canon

The floor `mcp>=2.0,<3.0` is immutable without a new Architectural Committee decision. A rollback to SDK 1.x is not considered.

### 2. Mandatory hardening package W1–W4

- **W1 — CI-floor job.** py3.12 with `mcp==2.0.0` (the floor itself), targeted tests: `test_mcp_sdk2_port`, `test_mcp_core_isolation`, `test_mcp_http_endpoint`; plus pip-audit on the floor profile with an ignore-list kept in sync with the Makefile (PYSEC-4146). The AST-targeted suite counts as the full equivalent while the isolation guard is green. **[Amended 2026-12-14: the leg pins `mcp==2.2.0` with a CLEAN audit and an `uv pip check` consistency guard — see Amendment.]**
- **W2 — guard completion of the `tools/call` leg.** `is_error` plus CWE-209 assertions: an error body carries no paths, stack traces, or exception text. Pin the escape band: the `_track_call` re-raise resolves to a JSON-RPC internal error.
- **W3 — store correction.** Executed 2026-12-14.
- **W4 — correction of project `gcw`.** Only by the owner's word — the CR-058 rule on cross-project sends (committee vote 2:1 against a direct write).

## Amendment (2026-12-14): the floor moves to 2.2

**Authority: the owner's directive in-session, 2026-12-14** («an advisory with an available fix is not ignored — update»; the W1 floor profile surfaced five CVEs published against mcp 2.0.0 itself — CVE-2026-59951/-116684/-116685/-116686/-115563, all fixed in 2.2.0). The "floor immutable" clause above yields: the floor is raised to **`mcp>=2.2,<3.0`** and the W1 leg pins `mcp==2.2.0` with a pip-audit that must be **CLEAN** (no advisory ignores anywhere since the S2-4 drop — the DB does not return PYSEC-2026-4146 for the locked pyjwt 2.15.1; a re-firing no-fix advisory re-takes a tracked ignore, #476 pattern). The "floor became a lie" signal is the `uv pip check` environment-consistency guard (a bare resolver downgrade would silently accept a core dependency that requires mcp>=2.3; the check refuses). Recorded in the store (`7cc7b9e8` wave record, owner-directive addendum); the team-local archcom contract carries the same dated amendment.

## Consequences

**Positive.** The canon question "which SDK generation" is settled with evidence, ending the re-migration ambiguity; the hardening package converts unverified assumptions (floor installability, error hygiene) into CI-enforced checks; the false-fact exposure in the coordination store is corrected at the source (W3).

**Accepted risks.** ~~The floor is not CI-verified until W1 lands~~ (closed: W1 landed, PR #539); PYSEC-4146: no live ignore — dropped 2026-12-14 as a no-op for the locked pyjwt 2.15.1 (issue #476 keeps the no-fix policy); the SBOM carries a dual httpx/httpx2 stack; the escape band is documented by the W2 pin rather than removed (cascade addendum: the band forwards third-party exception text verbatim — path disclosure to an authenticated peer remains an accepted residual, SEC-1); the "AST-targeted = full equivalent" claim depends on a green isolation guard.

**Revisit triggers.** A CVE in `mcp` 2.x with no fix in the 2.3.x line; a breaking SDK 3.x announcement (new committee); a 2.x blocker raised by a fleet session; degradation of the isolation guard.

## Alternatives considered

| Alternative | Why rejected |
|---|---|
| Nothing — status quo without hardening | leaves the findings open; the floor stays unverified |
| Pin `mcp<2` forever | rejected by the owner on 2026-12-11 as a crutch |
| Re-migration per store card `d3f1b582` | built on a false fact; repeats the incident #185 class |
| Direct write into project `gcw` | violates the CR-058 cross-project gate; committee vote 2:1 |
| Full test suite on the floor leg | AST isolation makes the targeted suite an equivalent at lower cost |
| Separate probe for the HTTP leg | one server object serves both legs; the targeted set already covers it |
| Let the fleet hit the floor by itself | a session guided by false memory may never open the repository |

## References

- Architectural Committee decision `cc50978e-cfc7-4802-a556-cc0c6898881f`; architecture contract `d48c12b8-58dc-42e2-969b-f37989f90255`; store-correction record `e083ab2b-fe8c-41dc-878c-b60d5cf97d56` — referenced by vesma-id; the team-local protocol and contract files are not repository paths.
- ADR-0023 — SDK in core dependencies (import isolation guard, pip-audit/SBOM binding).
- ADR-0050 — the MCP plane (streamable HTTP `/mcp`, Bearer, stateless).
- Incident #185 — the silent stdio death that produced the 2.x port.
- Store card `d3f1b582` (project `gcw`) — the false "vesma v1 low-level" fact; the W4 target.
- Reference implementation: jira-tempo-mcp 0.9.0, lane `ci-sdk-floor`.

---
Source: Architectural Committee verdict of 2026-12-14 ("MCP SDK 2.x for vesma-server — ACCEPT conditional"); authored by GCW Tech Writer from the ratified verdict; the committee chair commits after review.
