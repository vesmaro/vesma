"""Configuration management for Vesma."""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, Literal

import yaml
from click import ClickException
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, DotEnvSettingsSource, PydanticBaseSettingsSource

from vesma.fs_hardening import ensure_private_dir

logger = logging.getLogger(__name__)


class VesmaConfig(BaseModel):
    # Consolidated layout: everything lives under ~/.vesma/ (the 6.x
    # canonical home; the 5.x-era ~/.mnemos home is migrated only by the
    # explicit ``vesma migrate-store`` mover — never auto-touched).
    # Old scattered paths (~/mnemos-vault, a db at the ~/.vesma root) are
    # still auto-consolidated by ``Settings.migrate_layout()`` on first load.
    vault_path: Path = Path("~/.vesma/vault")
    data_dir: Path = Path("~/.vesma/data")
    db_name: str = "vesma.db"
    # M2: tag contract enforcement
    strict_tag_contract: bool = True
    # M10: auto-run the context filter on ingest (vesma_add / manager.add).
    # When True, raw_content is preserved and clean_content is populated;
    # filter failures are non-fatal (memory is still saved with raw content).
    auto_filter: bool = True
    # ADR-0019 §2 (B2b) — entry visibility policy for records created
    # WITHOUT an explicit ``status`` (an explicit ``status=`` in
    # MemoryCreate always keeps the pre-B2b contract and routes through
    # the N1 direct-seed gate):
    #   * "immediate" (default, the owner's model) — the content passes
    #     the fail-closed ingest gate (danger detectors + secret scan,
    #     the SAME Phase A verdict helper): clean ⇒ stored PUBLISHED with
    #     ``pipeline_state='pending'`` and findable at once; a refusal or
    #     a scanner error ⇒ stored RAW, invisible, zero-loss.
    #   * "curated" — stored RAW with ``pipeline_state='pending'``
    #     (invisible); visibility is granted only when the refine cycle
    #     completes and the refined projection passes the publication
    #     gate (refusal at that point enters the lane-(b) quarantine).
    # Canonical env override: VESMA_VESMA__VISIBILITY=curated.
    visibility: Literal["immediate", "curated"] = "immediate"
    # ADR-0030 A0 (issue #322) — deterministic relates_to auto-minting on
    # write: after every add, ONE synchronous hybrid search through the
    # EXISTING FTS+vector legs mints up to 3 `relates_to` edges to
    # near-duplicate candidates (provenance 'auto-dedupe', raised weight;
    # exclusions per ADR-0030 I4/§5/intra-project). DEFAULT ON (owner
    # decision 2026-09-28 «graphs on by default»): the A0-review density
    # gate was met on the live corpus (cohort >=0.5 edges/write, 7-day
    # window, ADR-0030 addendum B.1) — minting is the fuel line the
    # ecosystem builds on. Minting is best-effort: a minting failure
    # never fails the write.
    # Canonical env override: VESMA_VESMA__GRAPH_AUTO_MINT=false.
    graph_auto_mint: bool = True
    # ADR-0030 A0 (issue #324) — the 1-hop ``relates_to`` walk in the
    # search graph leg: the leg extends from ``supersedes`` (both
    # directions, unchanged) to also expand ``relates_to`` neighbours,
    # behind the SAME gates as the fused rows (status F1, project scope
    # F2, ADR-0019 §4/§5) and the existing decay rule. Invariants
    # I1-I3 are codified as mutation-verified contract tests
    # (tests/test_graph_walk_invariants.py) — the Security condition
    # for letting minted fuel reach search. DEFAULT OFF (post-R16
    # decision 2026-12-27): the owner decision of 2026-09-28 shipped it
    # ON, but the pre-registered probe R16 measured the walked leg at
    # -8% relative recall (0/65 gold arrivals; verdict NO-GO, the line
    # is a CR-019 graveyard) — the activity justification for a
    # default-ON flag is gone (divergence card 11b50dd2). The flag
    # CONTRACT is unchanged: an explicit yaml / env re-enable stays the
    # legitimate opt-in, and ``feedback_apply`` below stays independent
    # (inert while the walk does not run, per the ArchCom ruling).
    # Canonical env override: VESMA_VESMA__GRAPH_WALK=true.
    graph_walk: bool = False
    # ADR-0030 A1-S2 (issue #325) — feedback APPLY: the edge_stats
    # `used` counters multiply walked-block edge weights by a
    # SATURATING, bounded factor (I6: rank-only, bounded Δ per
    # principal — never eligibility, never the fused block, never past
    # the quota). INDEPENDENT of `graph_walk` by committee ruling
    # (ArchCom 2026-09-27, verdict (c) Security residual: independent
    # flag per leg): graph_walk=OFF ⇒ apply is inert (the walk does
    # not run); graph_walk=ON + feedback_apply=OFF ⇒ A1-S1 behavior
    # byte-identical. DEFAULT ON (owner decision 2026-09-28); capture
    # telemetry validated in the A0 7-day window.
    # Canonical env override: VESMA_VESMA__FEEDBACK_APPLY=false.
    feedback_apply: bool = True
    # vesma #96: workflow lifecycle guardrails. Stale-lock threshold governs
    # how long a lock survives before a different actor can take it over
    # without ``force`` (guardrail 2). Rate limit caps transitions per memory
    # per minute to prevent churn (guardrail 5) — it is per-memory, NOT
    # per-actor: churn on a single memory is throttled regardless of which
    # actor drives the transitions.
    workflow_stale_lock_threshold_hours: int = Field(default=24, ge=1, le=720)
    workflow_rate_limit_per_minute: int = Field(default=30, ge=1, le=1000)
    # vesma #125 W2 review F1: on_context_rewrite write-surface guardrails.
    # The rate limit counts STORED rewrite events per (project, session) per
    # minute — a deduplicated re-delivery performs no write and consumes no
    # quota, so at-least-once retry storms stay harmless. 0 disables the
    # limiter. Size caps reject oversized payloads at the boundary before
    # any write: content = the original block (default 1 MiB in chars),
    # diff = the advisory was→becomes payload (default 256 KiB in chars).
    context_rewrite_rate_limit_per_minute: int = Field(default=30, ge=0, le=10_000)
    # C10 (ArchCom 2026-08-27) — SECONDARY per-project aggregate ceiling:
    # total stored rewrite events per project per minute across ALL of
    # that project's sessions (the distinct-session count rides along in
    # the 429 message as the noisy-neighbor signal). Same 429/rate_limited
    # shape as the primary limiter; NULL-session events land in their own
    # bucket under the same knobs. 0 disables the aggregate ceiling (the
    # per-(project, session) limiter still applies). Default 300 = ten
    # sessions at full per-session burn; the residual noisy-neighbor risk
    # (one project starving its siblings on a shared node) is
    # ADR-0018-accepted (single-operator).
    context_rewrite_project_rate_limit_per_minute: int = Field(default=300, ge=0, le=100_000)
    context_rewrite_max_content_chars: int = Field(default=1_048_576, ge=1)
    context_rewrite_max_diff_chars: int = Field(default=262_144, ge=1)
    # C9 (ArchCom 2026-09-27, swarm v0a): per-(project, agent) cap on
    # awareness/operational-picture queries per minute. In-process
    # sliding window — the picture stores NOTHING (C2), so a SQL counter
    # over stored rows is structurally impossible; reads are not rows.
    # Over-limit degrades to a "rate-limited, retry later" line, never a
    # hard error (the composition contract must not break). Without the
    # cap a polling harness reconstructs a neighbor's timeline at
    # arbitrary resolution. 0 disables the limiter.
    # Canonical env override: VESMA_VESMA__AWARENESS_PICTURE_RATE_LIMIT_PER_MINUTE=0.
    awareness_picture_rate_limit_per_minute: int = Field(default=30, ge=0, le=10_000)

    # vesma-canon v1.0.0 (ADR-0003 engine obligation 4) — the
    # server-minted canon envelope ``metadata.canon.language`` for
    # checkpoints written by ``save_checkpoint``. One language per record
    # (canon §6): the operator declares the deployment's checkpoint body
    # language ONCE; the ``save_checkpoint`` ``language=`` parameter
    # overrides per call, WITHOUT heuristics (a per-record language
    # guess is explicitly out of scope — verdicts A/G condition 4).
    # Canon enum: "ru" | "en" (schemas/envelope.schema.json). The
    # validator enforces the same set at the manager boundary
    # (``checkpoint_canon_envelope`` raises ValueError fail-loud), so a
    # mistyped config value surfaces on the first save, not silently.
    # Canonical env override: VESMA_VESMA__CHECKPOINT_LANGUAGE=ru.
    checkpoint_language: Literal["ru", "en"] = "ru"
    # vesma-canon v1.0.0 (canon §9, ADR-0003 obligations 5-6) — the
    # write-path canon enforcement level. The validator
    # (``vesma.canon_validate``) runs on every record that CARRIES
    # ``metadata.canon`` at the write path (manager add/update incl. the
    # trusted ``save_checkpoint`` path); a record without the envelope is
    # OUT OF CANON SCOPE (canon §9 transitional rule — pre-canon and
    # imported rows are legacy, not violations) and is never validated.
    #   * "warn" (default) — violations are logged as machine-parseable
    #     warnings (code + memory id) and attached to the stored row as
    #     ``metadata["canon_warnings"]``; the write ALWAYS succeeds.
    #   * "strict" — violations REJECT the write on the CREATE path only
    #     (``manager.add``). Update paths never fail retroactively (canon
    #     §10 "new records only"): a legacy row's update must succeed even
    #     in strict mode.
    #   * "off" — no canon validation at all.
    # Strict stays default-off until vesma 6.0 (canon §9 freeze: the
    # warn telemetry decides the strict default, owner directive).
    # Canonical env override: VESMA_VESMA__CANON_MODE=strict.
    canon_mode: Literal["off", "warn", "strict"] = "warn"
    # ADR-0004 implementation (c) — decision-provider selection for the
    # «semantic if» seam (``vesma.decision_provider``). One interface,
    # four implementations; this picks which one call sites get from
    # ``vesma.decision_jev.resolve_decision_provider``.
    #   * "deterministic" (default) — the local baseline heuristics, zero
    #     I/O. The DEFAULT-OFF posture of the external leg: no flag, no
    #     key, no network attempt, ever.
    #   * "vesma" — the BUNDLED vesma-cortex-v1 model (W5d: local ONNX
    #     over 13 frozen pair features, zero network). Opt-in — the flag
    #     flips to "vesma" by an OWNER decision after field experience;
    #     the default stays "deterministic" (brief W5d §2.4). Load is
    #     fail-open: any CORTEX-E-* degrades to the deterministic
    #     provider with a machine-parseable warn; ingest is never
    #     blocked (inference-v1.md §7).
    #   * "jev" — the EXTERNAL OpenRouter router (``typesafe/jev-router``).
    #     Opt-in: outbound HTTP + per-call cost + the privacy gate runs
    #     BEFORE any call (secrets/danger/no-federate → typed refusal).
    #     Not wired into product decisions until calibrated under the
    #     pre-registered methodology (canon repo,
    #     docs/experiments/provider-calibration.md).
    #   * "off" — the seam is disabled entirely (call sites get None).
    # Canonical env override: VESMA_VESMA__DECISION_PROVIDER=vesma.
    decision_provider: Literal["off", "deterministic", "vesma", "jev"] = "deterministic"
    # NAME indirection for the Jev adapter's API key: the OpenRouter key
    # is read AT PROVIDER CONSTRUCTION from the environment variable
    # NAMED here (see ``resolve_decision_provider``). The secret itself
    # never enters config files, git or logs — config carries the NAME
    # of the env var, nothing else.
    decision_jev_api_key_env: str = Field(
        default="VESMA_OPENROUTER_API_KEY", min_length=1, max_length=256
    )
    # The Choice-arbiter v2 seam (W1-W3, ``vesma.merge_arbiter``): member
    # choice over a duplicate cluster AFTER the is-dup gate (v42 stays
    # untouched — separate contract, separate pin, ADR-0002 R2). Three
    # postures, ADR-0037 §8.3 verdict/action split:
    #   * "advisory" (default) — the arbiter runs on is-dup-gated
    #     near-dup clusters at write time: verdicts land in the
    #     structured log (machine-parseable MERGE-ARBITER lines) and the
    #     OBSERVATION mark ``same-message-other-envelope`` mints on
    #     CH-0/CH-5 sightings. NO fold ever happens: a spare copy is
    #     cheap, a false fold is irreversible.
    #   * "apply" — the consolidation executor runs on a keep verdict:
    #     marks carry over onto the keeper (ADR-0037 D6), the D3
    #     ``relates_to`` edge (provenance ``merge-arbiter``) mints, and
    #     folded rows go through the store's own Stage-1 tombstone.
    #     CODE INVARIANT (W1-W3 fix-slice, ``MERGE-E-GATE``): a fold
    #     executes ONLY when the answering is-dup leg is the bundled
    #     v42 provider — a cluster gated by the deterministic step rule,
    #     a degraded seam, or a foreign provider folds NOTHING (the run
    #     degrades to the advisory behavior with a machine-parseable
    #     warn). The template-twin class (live-store verification,
    #     2026-11-01) is exactly what v42 refuses and the bare cosine
    #     rule admits. Flipping this flag is an explicit deployment
    #     decision recorded right here in the config — never a silent
    #     default — and is made only after the executor has been
    #     exercised on a store copy (the W1-W3 verification report).
    #   * "off" — the arbiter seam is disabled (call sites skip).
    # Fail-open: any MERGE-E-* load/pin/infer refusal disables the
    # arbiter for the process with a machine-parseable warn — ingest is
    # never blocked (the verify-before-load refusal protects the
    # verdict, the wiring protects the write).
    # Canonical env override: VESMA_VESMA__MERGE_ARBITER=apply.
    merge_arbiter: Literal["off", "advisory", "apply"] = "advisory"


class LoggingConfig(BaseModel):
    """Logging configuration — file + console handlers with rotation.

    Set ``log_file`` to an empty path (``Path("")``) to disable file logging
    and emit to stderr only.

    ADR-0054 additions: the component level map (validated fail-fast),
    the age-based retention knob (hard ceiling = the metrics TTL), the
    hooks-ledger registry for the consolidated viewer, the JSON line
    opt-in, and the masking knob (default-on).
    """

    level: str = "INFO"  # DEBUG | INFO | WARNING | ERROR
    log_file: Path = Path("~/.vesma/logs/vesma.log")
    max_file_size_mb: int = Field(default=10, ge=1, le=1024)
    backup_count: int = Field(default=3, ge=0, le=100)
    format: str = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    date_format: str = "%Y-%m-%dT%H:%M:%S%z"  # UTC-shaped RFC3339 prefix
    # ── ADR-0054 ────────────────────────────────────────────────────────
    # Per-component levels: ``vesma.*`` namespaces are lazily validated
    # (syntax + level), third-party names outside the allowlist warn.
    components: dict[str, str] = Field(default_factory=dict)
    # Age-based retention for ROTATED files; 0 disables; ceiling = the
    # metrics TTL (ADR-0026) — one family of numbers at the ceiling.
    retention_days: int = Field(default=14, ge=0, le=90)
    # Hooks-ledger paths for `vesma service logs --source=hooks` (Q7 e).
    hooks_ledgers: list[str] = Field(default_factory=list)
    # Log line format: human text (default) or structured JSON opt-in.
    format_kind: Literal["text", "json"] = "text"
    # The masking choke — default-on; a benchmark breach may disable it
    # temporarily (documented escape hatch, not a secret-gigiena change).
    masking_enabled: bool = True


class EmbeddingConfig(BaseModel):
    # NM-1c (ADR-0021): the bundled vesma-embed model is the default.
    # Legacy values ("chromadb"/"chroma"/"default") migrate to nano with a
    # deprecation warning; quality-first operators can switch to "onnx".
    provider: str = "nano"  # nano | onnx | ollama | sentence-transformers
    # nano: bundled artifact name under src/vesma/models/, or a filesystem path
    # to a .onnx file; onnx/st: HF model ID. Renamed from "mnema-embed-v1"
    # in the vesma rebrand (weights byte-identical; old name resolved as a
    # deprecated fallback until 6.0).
    model: str = "vesma-embed-v1"
    onnx_file: str = "onnx/model.onnx"  # ONNX filename within HF repo
    ollama_url: str = "http://localhost:11434"
    # M15.2: pin HF Hub downloads to a specific revision to mitigate supply-chain
    # risk (CWE-494 — download of code without integrity check). Override via
    # VESMA_EMBEDDING__HF_REVISION env var or config.yaml. The default is
    # empty so the ``if not revision: raise`` guard in ONNXHubProvider fires
    # and forces operators to pin an explicit revision when using the ONNX
    # provider. When changing the ``model`` field, set ``hf_revision`` to a
    # matching pinned SHA/tag.
    hf_revision: str = ""


class SearchConfig(BaseModel):
    default_limit: int = 20
    # 0.5 balances the RRF legs (issue #300 probe): at alpha 0.7 the vector
    # leg structurally subordinates any FTS-only match (an FTS-rank-1 hit
    # scores 0.3/61 < a pure-vector rank-1 at 0.7/61); at alpha 0.5 they tie,
    # so FTS-rank-1 matches stop drowning. Measured on both embedder
    # regimes: governance +5.2pp (nano) / +1.04pp (lexical), knowledge
    # recall@5 +3.9pp (nano) / +3.7pp (lexical), zero G-neg displacement.
    hybrid_alpha: float = Field(default=0.5, ge=0.0, le=1.0)
    # Card 95ce32bd (owner directive 2026-12-11 «первым делом, критично»):
    # the raw RRF merge is date-blind — months-old rows outrank fresh
    # checkpoints at equal lexical strength (field fact: a «registry»
    # query surfaced 2026-08 rows while fresh ones existed in the store).
    # The fused score is multiplied by an exponential decay over the
    # row's ``created_at`` with THIS half-life in days (30 → a 30-day-old
    # row keeps half its score, a year-old keeps ~1.5%). The (score desc,
    # id asc) determinism contract (#280) is untouched: the factor is a
    # pure function of the row's own data. ``0`` disables the decay
    # (the pre-card ranking). Env: ``VESMA_SEARCH__RECENCY_HALF_LIFE_DAYS``.
    recency_half_life_days: float = Field(default=30.0, ge=0.0)
    # ADR-0030 A0 (issue #323) — used/rejected feedback CAPTURE into the
    # append-only ``edge_stats`` table (I5). DEFAULT ON (owner decision
    # 2026-09-28 «graphs on by default»): capture is the fuel
    # ``feedback_apply`` consumes — an apply without capture is
    # decorative, so the whole loop ships enabled together (capture
    # telemetry was validated in the A0 7-day window; I5 caps volume,
    # capture-only has zero ranking influence). Flag off =
    # ``report_search_feedback`` performs no writes and no telemetry
    # (and ``feedback_apply`` stays inert on an empty counter set).
    # Env: ``VESMA_SEARCH__FEEDBACK_CAPTURE_ENABLED``.
    feedback_capture_enabled: bool = True
    # cli-audit 2026-10-08 (P1 #9) + cascade fix 2026-10-09: machine-wide
    # ON/OFF switch for the CLI `search` relevance gate. Default true —
    # the CLI drops results that carry no lexical (FTS) match and whose raw
    # semantic similarity is below the floor (a garbage query says "no
    # relevant results" instead of returning the whole store). ``false``
    # disables the gate unconditionally (pure ranking); an explicit
    # ``--threshold`` still wins for a single call. MCP/HTTP surfaces are
    # unaffected (they never gated). Env:
    # ``VESMA_SEARCH__CLI_RELEVANCE_GATE``.
    cli_relevance_gate: bool = True
    # cli-audit 2026-10-08 (P1 #9): the minimum RAW vector-leg cosine for a
    # semantic-only candidate to count as relevant when the CLI `search`
    # gate is ON (see ``cli_relevance_gate``; MCP/HTTP keep returning
    # everything unless the caller filters). This is a PURE THRESHOLD now:
    # 0.0 (the default) means "no explicit floor configured" — the CLI then
    # uses its built-in calibrated default (see
    # cli.main._DEFAULT_SEARCH_RELEVANCE); disabling the gate is the
    # SEPARATE ``cli_relevance_gate: false`` key, not this knob (a 0 here
    # used to be overloaded as "unset" and silently re-armed the gate an
    # operator meant to turn off). The scale is embedder-specific: the
    # bundled nano model is anisotropic (garbage ≈ 0.5, related ≈ 0.88
    # — measured 2026-10-09), hashing test embedders are orthogonal
    # (garbage ≈ 0.0), so tune per provider via
    # ``VESMA_SEARCH__MIN_RELEVANCE``.
    min_relevance: float = Field(default=0.0, ge=0.0, le=1.0)


class ApiConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8787
    # T-CORS: browser cross-origin allow-list for vesma-eyes
    # Default is strict - CORS disabled, no origin permitted.
    cors_enabled: bool = False
    cors_allow_origins: list[str] = []
    cors_allow_credentials: bool = False
    cors_allow_methods: list[str] = ["GET", "POST", "DELETE"]
    cors_allow_headers: list[str] = ["Authorization", "Content-Type"]
    # T-AUTH additions (ADR-0014) ─────────────────────────────────────────────
    auth_enabled: bool = False  # default off — safe for loopback-only bind
    totp_enabled: bool = False  # default off — safe for loopback-only bind
    # env-only; never written to disk — VESMA_API__TOTP_MASTER_KEY
    totp_master_key: SecretStr = SecretStr("")
    session_ttl_sec: int = Field(default=8 * 3600, ge=300, le=24 * 3600)
    session_pin_ip: bool = False  # bind session to creation IP
    behind_tls_proxy: bool = False  # operator-asserted TLS termination ahead
    trusted_proxies: list[str] = Field(default_factory=list)  # CIDRs for X-Forwarded-*


class McpNamespaceConfig(BaseModel):
    """ADR-0050 §4/§5 (wave W3) — the /mcp namespace plane knobs."""

    model_config = ConfigDict(extra="forbid")

    # Cross-read aperture for FOREIGN (not-this-identity) records on the
    # /mcp read surfaces. ``published_only`` (default) mirrors the
    # awareness cross-silo cap: the identity's own rows are always served
    # in full, foreign rows only in their published projection.
    # ``own_only`` is the strict deployment posture (no foreign rows at
    # all). The Literal fails closed at Settings construction — an
    # unknown value never boots a server.
    cross_read: Literal["published_only", "own_only"] = "published_only"


class McpQuotaConfig(BaseModel):
    """ADR-0050 §4 (wave W3) — the /mcp resource axis (per-token quota)."""

    model_config = ConfigDict(extra="forbid")

    # Sliding-window cap of tool calls per agent token per minute (key =
    # the token jti). 120 is the ratified default; None disables the cap
    # (a single-operator home box). The 429 carries Retry-After.
    calls_per_minute: int | None = Field(default=120, ge=1)


class McpFrontConfig(BaseModel):
    """ADR-0050 W2 (F2) — the component-front knobs (``mcp.front.*``).

    The component front (``contrib/mcp-front/`` — the supervised
    stateless streamable-HTTP proxy that gives harnesses ONE entry point
    to the core ``/mcp`` plane) reads these as the deployment's declared
    defaults; the operative literals live in the component manifest (the
    CM grammar has no port placeholder — the operator template pins them
    with OPERATOR-EDIT marks). The front itself authenticates nothing
    (C2: identity carrier, the core W1 gate stays authoritative) — the
    ONLY security-relevant knob is ``target``: it is where harness
    ``Authorization`` headers GO, so a non-loopback value is refused
    fail-closed at Settings construction (token-exfiltration guard; a
    remote-core deployment needs an explicit future opt-out).

    ``extra="forbid"`` — same fail-closed posture as the rest of
    ``McpConfig`` (cascade review F-6, wave W3).
    """

    model_config = ConfigDict(extra="forbid")

    # The front's listen port (what the component manifest's argv and
    # health probe must agree on). 8790 is the port the prod ``mcp``
    # config section reserves for the MCP plane; NOTE: the mesh TCP leg
    # (``mesh.tcp.port``, default-off Phase-2 k8s form) defaults to the
    # SAME number — enabling both on one box requires moving one of them.
    port: int = Field(default=8790, ge=1, le=65535)
    # The core MCP plane URL the front forwards to. Loopback-only
    # (validated fail-closed — see the class docstring).
    target: str = Field(default="http://127.0.0.1:8787/mcp/", max_length=2048)
    # Upstream timeout, seconds (connect/read/write/pool alike). MCP tool
    # calls can run long against a big store — the default is generous.
    timeout: float = Field(default=60.0, gt=0.0, le=3600.0)

    @field_validator("target")
    @classmethod
    def _target_is_loopback(cls, value: str) -> str:
        """C2 guard: refuse any non-loopback front target at boot time.

        Lazy import on purpose — :mod:`vesma.mcp_front` is the child
        process's module (imports httpx); a config that never names a
        front target should not pull it at import time.
        """
        from vesma.mcp_front import validate_target

        try:
            return validate_target(value)
        except ValueError as exc:
            raise ValueError(f"mcp.front.target: {exc}") from exc


class McpConfig(BaseModel):
    """ADR-0050 — the MCP plane config.

    ``extra="forbid"`` (cascade review F-6, wave W3): this section now
    carries fail-closed SECURITY knobs (``namespace.cross_read``,
    ``quota.calls_per_minute``) — a key parked at the wrong nesting level
    (``mcp: {cross_read: …}`` instead of
    ``mcp: {namespace: {cross_read: …}}``) or a typo'd knob name must
    refuse to boot LOUDLY, never silently fall back to the default
    aperture while the operator believes the strict one is active.
    """

    model_config = ConfigDict(extra="forbid")

    transport: str = "stdio"
    # ADR-0050 W1 — the in-core MCP streamable HTTP plane (``/mcp`` on the
    # ``vesma serve`` app). Enabled by default; when False the endpoint
    # answers 404 and nothing else changes (no task group, no token store).
    # Auth is NOT a lever: every request to ``/mcp`` requires a Bearer
    # agent token (fail-closed) — loopback trust of the REST API never
    # extends to this surface.
    endpoint_enabled: bool = True
    # ADR-0050 W3 — harness isolation on the plane: enforced
    # ``agent:<slug>`` namespaces and per-token quotas live in the nested
    # groups below (the local CLI / stdio MCP plane is untouched by both).
    namespace: McpNamespaceConfig = McpNamespaceConfig()
    quota: McpQuotaConfig = McpQuotaConfig()
    # ADR-0050 W2 (F2) — the component front's declared deployment
    # defaults (``contrib/mcp-front/``; the manifest carries the
    # operative literals). Additive: configs without the key parse
    # unchanged.
    front: McpFrontConfig = Field(default_factory=McpFrontConfig)


class WatcherConfig(BaseModel):
    paths: list[str] = []
    # M8: enable path-scoped rules ingest
    include_rules: bool = False
    ignore_dirs: list[str] = [
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "dist",
        "build",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    ]
    extensions: list[str] = [
        ".md",
        ".py",
        ".js",
        ".ts",
        ".yaml",
        ".yml",
        ".toml",
        ".json",
        ".txt",
        ".rst",
        ".sh",
        ".css",
        ".html",
        ".sql",
    ]
    max_file_size_kb: int = 512
    auto_scan: bool = True
    auto_translate: bool = False


class LLMConfig(BaseModel):
    """Multi-provider LLM configuration (M4 synthesis workers, M10 context filter)."""

    provider: str = "ollama"  # anthropic | openai | azure_openai | ollama | gemini
    model: str = "qwen2.5:3b"
    # Ollama
    ollama_url: str = "http://localhost:11434"
    # OpenAI
    openai_api_key: SecretStr = SecretStr("")
    openai_base_url: str = ""
    # Azure OpenAI
    azure_endpoint: str = ""
    azure_api_version: str = "2024-02-01"
    azure_deployment: str = ""
    # Anthropic
    anthropic_api_key: SecretStr = SecretStr("")
    # Google Gemini
    gemini_api_key: SecretStr = SecretStr("")
    temperature: float = 0.3
    max_tokens: int = 4096


class AutomationConfig(BaseModel):
    """M5 — policy engine / scheduler configuration."""

    enabled: bool = True
    # APScheduler interval for periodic tasks
    scheduler_interval_sec: int = Field(default=300, ge=30, le=86400)
    # Debounce after vault write events
    event_debounce_sec: int = Field(default=45, ge=5, le=3600)
    # Minimum raw entries required before auto-clustering triggers
    min_raw_to_trigger: int = Field(default=3, ge=1, le=10000)
    # Cooldown between automated pipeline runs
    cooldown_sec: int = Field(default=180, ge=10, le=86400)


class RuntimeConfig(BaseModel):
    # Hard cap for CPU-bound thread pools (BLAS/OMP/ONNX/tokenizers)
    cpu_threads: int = Field(default=4, ge=1, le=64)
    # Uvicorn worker processes for `vesma serve` (binary: legacy `vesma serve`)
    uvicorn_workers: int = Field(default=1, ge=1, le=8)


class CCRConfig(BaseModel):
    """P1-4 — CCR (Compress-Cache-Retrieve) reversible compression.

    Inspired by headroom's CCR (https://github.com/headroomlabs-ai/headroom),
    Apache 2.0. We implement our own version integrated into the existing
    Vesma SQLite store (one DB, one backup) with FTS5 snippet retrieval
    and per-project scoping.
    """

    enabled: bool = True
    # Cache entries older than this are eligible for cleanup (days).
    # B1.0 (ADR-0053): default 30 — owner-ratified 2026-12-04 (was 7).
    ttl_days: int = Field(default=30, ge=1, le=365)
    # LRU eviction kicks in when the entry count exceeds this.
    max_entries: int = Field(default=10000, ge=100, le=1_000_000)
    # Content shorter than this (chars) is returned as-is — not cached,
    # not compressed (tiny content has no token savings).
    min_size_chars: int = Field(default=500, ge=50, le=100_000)
    # Number of snippet fragments returned by retrieve(query=...).
    snippet_count: int = Field(default=5, ge=1, le=50)
    # Token budget passed to apply_filter for the compress stage.
    filter_budget: int = Field(default=4096, ge=256, le=1_000_000)
    # ADR-0018 P0 — issuance guard. When True, retrieve refuses to issue
    # content whose scan detected a secret (refused=True, no content in
    # the response). Default False → redact-and-issue: matched spans are
    # replaced with <REDACTED:<pattern>> in the returned payload only;
    # the stored original is never mutated (zero-loss storage).
    retrieve_refuse_on_secret: bool = False
    # ADR-0018 P1-b (Security findings 1+4, CWE-668 ergonomics) — when
    # True, retrieving a project-scoped cache entry WITHOUT a matching
    # ``project`` argument is DENIED (refused=True, no content) instead
    # of merely logged as a WARNING. Default False preserves the legacy
    # unscoped behavior for callers without project context (the
    # WARNING still fires); flip to True on single-project deployments
    # to make the scope check enforceable.
    require_project_match: bool = False
    # A2 (ArchCom 2026-08-27) — strict marker validation on issuance.
    # When True, a MARKER-SHAPED retrieve (one carrying original_chars
    # and/or agent/session identity from a [compressed: ...] marker)
    # must pass existence (project-scoped, after A1), original_chars
    # integrity, and provenance (the cache row's issuer ledger must
    # match the caller's trusted issuer context) BEFORE any content is
    # issued; a failed check returns refused=True with no content
    # (fail-closed). Plain hash-only retrieves are unaffected. Default
    # False until W3 automation ships; flip to True in the automation
    # config so hooks redeem only markers minted in their own
    # agent/session context. Per-call ``validate_marker`` overrides.
    validate_markers: bool = False
    # P1-5/T3: background CCR cleanup interval (seconds). Default 1200s = 20 min.
    # The processor loop runs every `interval_sec` (default 120s); CCR cleanup runs
    # every `ccr_cleanup_interval_sec` to avoid scanning the cache table every cycle.
    ccr_cleanup_interval_sec: int = Field(default=1200, ge=60, le=86400)


class HooksConfig(BaseModel):
    """ADR-0017 D1 lifecycle hooks (vesma #125, Wave 3).

    The hooks themselves (``pre_llm_call`` / ``on_session_start`` /
    ``post_tool_call``) are stateless thin wrappers over the manager's
    existing recall / assemble / compress paths — exposing them adds no
    capability the MCP/REST surfaces do not already have, so there is no
    master ``enabled`` switch (tool-surface exposure is a server concern,
    not per-hook config). The ONLY behavior knob is autocompression,
    which turns ``post_tool_call`` from a no-op envelope into a
    side-effecting CCR write.
    """

    # post_tool_call autocompression (ADR-0018 Phase 1): compress the
    # tool output via CCR and return the marker to substitute. Default
    # False — a side-effecting write is opt-in; automation deployments
    # (the W3+ harness configs) enable it. The per-call ``auto_compress``
    # argument overrides per invocation.
    auto_compress: bool = False
    # W3 review F3, re-ratified by ADR-0053 §Контролы B п.2 — hard cap on
    # ``post_tool_call`` ``output_text`` (in characters). A COMPRESSION
    # cap: an oversized payload SKIPS the compression (nothing reaches
    # ccr_store/FTS) but still takes the secret scan — the scanned
    # (masked) text returns in the response with ``skip_reason:
    # 'over_cap'``; the hook never rejects. Default matches the
    # ``vesma.context_rewrite_max_content_chars`` caps convention
    # (1 MiB in chars). 0 disables the cap.
    max_output_chars: int = Field(default=1_048_576, ge=0, le=100_000_000)
    # ADR-0053 B1.2 — the synchronous compression budget for
    # ``post_tool_call`` (the ADR's "синхронный бюджет ≤200-300 мс").
    # When the CCR compress does not finish within the budget, the hook
    # returns the RAW output with ``unscanned: true`` plus the typed
    # ``{skip_reason: 'timeout'}`` ledger event — never raises, never
    # stalls the agent turn (fail-open, but LOUD). 0 disables the
    # timebox. The per-call ``deadline_ms`` argument overrides per
    # invocation.
    post_tool_call_deadline_ms: int = Field(default=300, ge=0, le=60_000)
    # B1.5 no-gain guard, lower bound (defect 1611406c): ``post_tool_call``
    # outputs SMALLER than this many characters skip the compression
    # entirely — the cheap pre-check runs BEFORE any compression attempt
    # (no worker thread, no compress call): a tiny output has nothing to
    # squeeze, and handing back a near-verbatim "compressed" body would
    # only duplicate the window (the measured token-negative branch).
    # The skip is the typed B1.2 ledger event ``skip_reason: 'no_gain'``
    # and the raw passthrough carries ``unscanned: true`` (the
    # compress_off semantics — nothing was scanned on this path). 0
    # disables the lower bound. The unit suffix follows the
    # ``max_output_chars`` chars convention.
    min_output_chars: int = Field(default=2_048, ge=0)
    # B1.5 no-gain guard, gain threshold (defect 1611406c): a finished
    # compression whose ``reduction_pct`` (already in the CCR envelope)
    # lands BELOW this percentage has its ``compressed_text``/``marker``
    # WITHHELD from the hook response (``compressed: false``,
    # ``skip_reason: 'no_gain'``, the raw output stays in the harness
    # window) — appending a ≈0% "compressed" duplicate measured
    # token-negative on real tool outputs (MCP JSON / file reads / bash).
    # The compress itself has already run and its cache row landed (the
    # timeout path's accepted background-landing pattern) — a later
    # identical output hits the cache and pays nothing. A NEGATIVE
    # reduction (the compressed body larger than the input) skips under
    # ANY non-negative threshold — compression must never make the
    # window bigger. 0 keeps only that expansion guard. The reconcile
    # n↔m accounting is unchanged: the skip is the typed ``no_gain``
    # fallback row (counts in m, attributed in the reasons map).
    min_reduction_pct: float = Field(default=10.0, ge=0.0, le=100.0)


class LanesConfig(BaseModel):
    """ADR-0025 E1 — deterministic retrieval lanes (vesma #253).

    Lanes dispatch is a recall SUB-STAGE of ``assemble_context``
    (``vesma/lanes.py``): rules/decisions ride deterministic SQL
    (``list_all(tags=...)``), knowledge keeps the hybrid RRF recall with
    governance rows excluded, checkpoints stay on the
    ``on_session_start`` bootstrap channel. ``STAGE_ORDER`` and
    ``hooks.py`` are unchanged.

    ONE switch, default OFF — there is no second enablement path. With
    ``enabled=False`` the assemble code path is identical to the
    pre-E1 pipeline: no lane queries run and the assembled output is
    byte-identical (the ``lane`` block field is omitted entirely when
    off, not rendered as a default value). Canonical env override:
    ``VESMA_LANES__ENABLED=true``.

    ``type_boost`` is NOT a second lanes enablement path — it is the E3
    leg B0 treatment (E0 §1.1: "type-boost of rules/decisions at recall
    — one ranking line, zero meta-level", issue #277): governance rows
    keep arriving through the ordinary RRF recall only, but their
    scores are multiplied by ``lanes.B0_TYPE_BOOST_FACTOR`` and the
    candidate list is re-ranked by score. Zero meta-level: no lane
    queries, no lane ordering, no byte-stable pinned prefix. The two
    treatments are mutually exclusive (a leg is exactly one of
    A / B0 / B) — enabling both is a configuration bug, raised here.
    With both flags off the code path is byte-identical to the pre-E1
    pipeline. Canonical env override: ``VESMA_LANES__TYPE_BOOST=true``.
    """

    enabled: bool = False
    type_boost: bool = False

    @model_validator(mode="after")
    def _treatments_are_exclusive(self) -> LanesConfig:
        """E0 §1.1 — ``enabled`` (leg B) and ``type_boost`` (leg B0) are
        alternative treatments of the SAME experiment; composing them is
        an unregistered fourth leg and is refused at the config boundary."""
        if self.enabled and self.type_boost:
            raise ValueError(
                "LanesConfig: 'enabled' (E0 §1.1 leg B) and 'type_boost' (leg B0) "
                "are mutually exclusive treatments — a leg is exactly one of A/B0/B"
            )
        return self


class SectorsConfig(BaseModel):
    """VESMA-R14.7 — the cache-first sector template (archcom 2026-12-21
    verdict 7343829e; owner ratification 0148ef78).

    Sectors are VIEWS over the ADR-0025 retrieval lanes (zero new SQL —
    the C1 lane-add ≤50 ms discipline): S1 session-stable = the
    deterministic rules/decisions lanes (~15% of budget, hard cap, the
    prefix), S2 phase-stable = the knowledge lane (the residual, ≥60%
    by construction), S3 per-turn = the session/foreign tail lanes
    (~25%, hard cap, the tail). Under the knob the deterministic lanes
    present APPEND-ONLY oldest-first, so a mid-session governance
    addition extends the S1 tail instead of rewriting the prefix head.

    ONE switch, default OFF — with ``enabled=False`` the assemble code
    path is byte-identical to the pre-R14.7 pipeline (no sector sort
    composition, no sector budget partition, no ``sector`` block field,
    no ``stats.sectors`` telemetry; pinned). Requires ``lanes.enabled``
    — a sector without lanes has no legs to view; enforced at the
    assemble point of use (the LanesConfig mutex discipline). The
    repo-map / tool-palette / beacon knobs are NOT touched by this
    template — flipping walk/palette is a separate post-R16 decision.
    Canonical env override: ``VESMA_SECTORS__ENABLED=true``.
    """

    enabled: bool = False


class SessionLedgerConfig(BaseModel):
    """VESMA-R14.1 — Session Context Ledger (archcom 2026-12-21, verdicts
    edea66ac + 7343829e, ratified by the owner 2026-12-21; contract
    §2/§3 blocking conditions).

    The ledger is a ROLE over the ``memories`` pipeline: session rows
    (tag ``vesma:session``, server-minted ``metadata.ledger`` envelope)
    excluded from every knowledge route and served only through the
    identity-gated session-lane in ``assemble_context``. These knobs are
    the hygiene plane the contract makes blocking for R14.1:

    * ``enabled`` — the kill switch (SecE P0). OFF is the fail-safe
      posture: the flush API refuses (409/``LedgerDisabledError``), the
      session-lane stays silent, and the assembled output is byte-identical
      to the ledger-absent pipeline (pinned by tests). Reading surfaces
      that already hold row ids (``vesma ledger status/verify/purge`` CLI)
      keep working — a kill switch must not orphan existing data.
      Per-project opt-out rides the meta table (``vesma ledger disable
      --project <slug>``), the same config-free plane as the awareness
      cursors. Canonical env override: ``VESMA_SESSION_LEDGER__ENABLED=false``.
    * rate limits — two-level, per class (ADR-0018 W2-F1 pattern). The
      NORMAL class counts ordinary flush writes per (project, session)
      and per project per minute. The PRIORITY class (compact-flush,
      ``ledger.priority="compact"``) owns SEPARATE, higher buckets and is
      never checked against the normal ones — a compact-boundary flush
      must not deadlock on the ledger's own anti-spam (the SSE-rate-limit
      lesson). Deduplicated deliveries consume no quota.
    * ``max_total_bytes`` — global backpressure ceiling over all ledger
      rows (SecE P0, 429-class ``LedgerBackpressureError``, loud). 0
      disables the ceiling. Recomputed exactly on purge; advisory counter
      between flushes (meta key, flush-lock serialized).
    * ``ttl_days`` — retention of raw session chronology, default 30 days
      (aligned with ``CCRConfig.ttl_days``; contract §3). R14.4 wires the
      cleanup: the background processor loop (not a new worker) purges
      expired ledger rows on the ``ttl_cleanup_interval_sec`` cadence,
      bounded by ``ttl_cleanup_max_rows`` per run and reusing the purge
      cascade (rows + FTS + vectors + cursors + byte counter). Expiry is
      anchored at row creation (``created_at < now - ttl_days``); a
      closed session's closure stamp is the serving-rotation plane, NOT
      a second timer. ``ttl_cleanup_enabled=false`` is the knob-off
      (byte-identical no-op; pinned); the global ``enabled=false`` kill
      switch also stops cleanup (never delete behind a kill switch).
    * lane budget — the session-lane takes at most ``lane_budget_share``
      of the caller's assemble budget (whole blocks, never mid-block) and
      at most ``lane_max_blocks``; below ``lane_min_score`` the lane is
      SILENT (anti-stickiness floor: silence beats noise, contract §4.3).
    * R14.2 vectorization — ``vectors_enabled`` switches the async
      chunk-vectorization surface (the flush-fed queue drain + the heal
      backstop + the session-lane vector leg; OFF pins the R14.1
      FTS-only lane). ``chunk_max_tokens`` is the token-gate ceiling
      (capped at the nano input cap 256 — a chunk never reaches the
      embedder longer than the model input, so the embedder-side
      truncation can never silently cut a tail). The floor value is
      shared: the session-lane applies ``lane_min_score`` to BOTH legs
      (bm25 for FTS, cosine for vectors).
      ``vector_chunk_budget_per_cycle`` bounds the queue drain's embed
      attempts per processor cycle — a bounded drain keeps the ≤120 s
      FTS-only degradation contract while a big flush drains over a few
      cycles.
    """

    enabled: bool = True
    writes_per_minute_per_session: int = Field(default=60, ge=0, le=10_000)
    writes_per_minute_per_project: int = Field(default=600, ge=0, le=100_000)
    priority_writes_per_minute_per_session: int = Field(default=240, ge=0, le=10_000)
    priority_writes_per_minute_per_project: int = Field(default=1200, ge=0, le=100_000)
    max_total_bytes: int = Field(default=268_435_456, ge=0)  # 256 MiB; 0 disables
    ttl_days: int = Field(default=30, ge=1, le=365)
    # Kept CONSISTENT with the normal per-session limiter (60/min): a full
    # flush group must fit the bucket even before the R14.3 headroom split —
    # at 64 vs 60 every full group refused WHOLE (batch-atomic, contract §2.2)
    # with recent=0: the rollout drain deadlocked (post-train map ae7564d5,
    # 2026-12-24). 48 = 60 minus a 12-row safety margin; the headroom-aware
    # grouping in the rollout ingester makes any numeric combination
    # deadlock-free, this default keeps naive callers self-consistent.
    # The cap is CLASS-INDEPENDENT under the class-split limiters: one
    # group size serves both the normal and the priority flush surface
    # (the priority buckets are higher, so a group never trips them first).
    max_items_per_flush: int = Field(default=48, ge=1, le=1000)
    max_content_chars: int = Field(default=1_048_576, ge=1)
    lane_budget_share: float = Field(default=0.2, gt=0.0, le=1.0)
    lane_max_blocks: int = Field(default=6, ge=1, le=100)
    lane_min_score: float = Field(default=0.3, ge=0.0, le=1.0)
    # R14.2 — vectorization plane (contract phases table, row R14.2).
    vectors_enabled: bool = True
    chunk_max_tokens: int = Field(default=256, ge=16, le=256)
    vector_chunk_budget_per_cycle: int = Field(default=100, ge=1, le=10_000)
    # R14.3 — compact bridge, rollout watch-and-copy ingester (archcom
    # contract phases table row R14.3). The ingester tails the harness's
    # model-io rollout files and flushes their deltas into the ledger as
    # ``diff`` rows through the ONE flush surface (rate limits, at-rest
    # redaction, content-hash dedup all reused — no second write path).
    #
    # FAIL-CLOSED posture (the whole plane is OFF by default, every
    # enabling input must be present):
    # * ``rollout_watch_enabled`` — the component master switch, default
    #   False (the contract is silent on a default-on; fail-safe wins).
    # * ``rollout_watch_path`` — the harness rollout DIRECTORY to watch
    #   (files ``model-io-sess_*.jsonl`` are tracked). Empty string = the
    #   component stays OFF even when enabled. Set it explicitly to the
    #   zcode home's ``cli/rollout`` directory — mind the distrobox/host
    #   HOME duality (``~/.zcode/cli/rollout`` resolves against the
    #   SERVICE's HOME, which under distrobox is NOT the host user's
    #   home; an absolute path is the only safe spelling).
    # * ``rollout_project`` / ``rollout_agent`` — the ledger identity the
    #   ingested rows carry (the rollout filename supplies only the
    #   session half). Both REQUIRED for the component to run.
    # * ``rollout_max_bytes_per_cycle`` — the delta-byte budget per
    #   processor cycle (the R14.2 ``vector_chunk_budget_per_cycle``
    #   pattern): a bounded drain, a big backlog catches up over cycles.
    # * ``rollout_max_files`` — the tracked-file cap (the harness's LRU
    #   rotation keeps ~3 live files; the cap picks the most recently
    #   modified matches, so cold files never occupy slots).
    rollout_watch_enabled: bool = False
    rollout_watch_path: str = ""
    rollout_project: str = ""
    rollout_agent: str = ""
    rollout_max_bytes_per_cycle: int = Field(default=65_536, ge=1024, le=10_000_000)
    rollout_max_files: int = Field(default=8, ge=1, le=64)
    # R14.4 — hygiene plane (archcom contract §4 row R14.4 + ADR-0059
    # §9: closure rotation, TTL cleanup, serving-cursor/decay).
    #
    # * ``ttl_cleanup_enabled`` / ``ttl_cleanup_interval_sec`` /
    #   ``ttl_cleanup_max_rows`` — the TTL cleanup tick's own cadence
    #   (the ``ccr_cleanup_interval_sec`` pattern: the processor loop runs
    #   every 120 s, cleanup scans on its own interval) and its per-run
    #   bound. Idempotent; a big backlog drains over several ticks.
    # * ``serving_cursor_enabled`` — the anti-stickiness serving cursor
    #   (contract §4 §Reading: "anti-stickiness §4.3 + serving-cursor
    #   (R14.4)"). Per-row-id state tracks how many times a block was
    #   served in THIS session and the consecutive serve streak; a
    #   repeated block's fused rank is multiplied by
    #   ``serving_decay ** served_count`` and a block already served
    #   ``serving_max_consecutive`` times in a row is SKIPPED on the next
    #   assembly (the contract gate: sticky chunks are not served a 3rd
    #   time in a row; the skip resets the streak). OFF pins the R14.3
    #   behaviour byte-for-byte (no cursor state, no new stats keys).
    # * ``serving_decay`` — multiplicative rank decay per prior serve
    #   (0.5 default: served once → half score, twice → quarter). 1.0
    #   disables the rank effect while the consecutive cap still bites.
    # * ``serving_max_consecutive`` — consecutive-serve streak cap
    #   (default 2: the third consecutive assembly skips the block).
    ttl_cleanup_enabled: bool = True
    ttl_cleanup_interval_sec: int = Field(default=1200, ge=60, le=86_400)
    ttl_cleanup_max_rows: int = Field(default=500, ge=1, le=100_000)
    serving_cursor_enabled: bool = True
    serving_decay: float = Field(default=0.5, gt=0.0, le=1.0)
    serving_max_consecutive: int = Field(default=2, ge=1, le=100)

    @model_validator(mode="after")
    def _flush_cap_not_above_session_limiter(self) -> SessionLedgerConfig:
        """Warn when a full-cap flush group cannot fit an EMPTY session bucket.

        ``writes_per_minute_per_session`` at or below ``max_items_per_flush``
        means a naive caller that builds a full-cap group and flushes it at
        ``recent=0`` gets a batch-atomic WHOLE refusal (contract §2.2) — the
        exact default-deadlock shape of map ae7564d5. The rollout ingester is
        protected STRUCTURALLY (headroom-aware grouping, map ae7564d5 fix),
        but REST/CLI callers are not — hence a WARNING, not an error: a
        RATE LIMITED refusal is a legal contract response for API callers,
        only the structural self-consistency of the defaults is advised here.
        """
        if 0 < self.writes_per_minute_per_session <= self.max_items_per_flush:
            warnings.warn(
                "session_ledger.writes_per_minute_per_session "
                f"({self.writes_per_minute_per_session}) <= max_items_per_flush "
                f"({self.max_items_per_flush}): a naive full-cap caller refuses "
                "WHOLE at recent=0 — partial-safe ingester is protected "
                "structurally, REST/CLI callers are not; consider "
                "max_items_per_flush < writes_per_minute_per_session",
                UserWarning,
                stacklevel=2,
            )
        return self


class CacheAlignerConfig(BaseModel):
    """P1-5 — CacheAligner prefix stabilization.

    Inspired by headroom's CacheAligner
    (https://github.com/headroomlabs-ai/headroom, Apache 2.0). Original
    implementation — no headroom code is imported.

    When enabled, dynamic content (timestamps, UUIDs, session ids, tokens)
    is relocated to the end of system-prompt-like text so the prefix stays
    byte-identical across requests and provider KV caches
    (Anthropic ``cache_control``, OpenAI prefix caching) hit.
    """

    enabled: bool = True
    # Toggle individual extractor kinds. Disabling a kind means those
    # spans stay in-place (not relocated). Useful for workloads where a
    # kind is known to be stable (e.g. a fixed session id per session).
    extract_timestamps: bool = True
    extract_uuids: bool = True
    extract_session_ids: bool = True
    extract_dates: bool = True
    extract_tokens: bool = True


class OutputStyleConfig(BaseModel):
    """P1-7 — Output token reduction via verbosity steering + effort routing.

    Inspired by headroom's output token reduction work. Original
    implementation. These are *hints* injected into tool result framing
    and passed through to the caller — they are not model config changes.
    """

    enabled: bool = True
    # Default verbosity when the caller does not specify one.
    #   "default" — preserve current behaviour (no steering injected).
    #   "terse"   — inject "be terse, no preambles, no restated context".
    #   "minimal" — inject "absolute minimum, facts only".
    default_verbosity: str = "default"
    # Default reasoning effort hint when the caller does not specify one.
    #   "low" / "medium" / "high" — dial thinking depth for routine steps.
    default_effort: str = "medium"


def _reject_degenerate_project_slugs(
    field_name: str,
    projects: list[str],
    *,
    allow_wildcard: bool,
) -> None:
    """Fail-closed config gate for federation project lists (review MAJOR).

    Blank slugs are refused everywhere: the memories table DEFAULTs
    ``project`` to ``''``, so an ``''`` entry in an allow-list matches
    every UNTAGGED record in SQL (``project IN ('')``) — a silent
    fail-open against the mesh-server untagged-record deny.
    ``'*'`` is refused in ``shared_projects``: the wildcard is a
    PER-PEER concept (:attr:`PeerConfig.allowed_projects`, documented);
    a ``'*'`` in the global shared list would flow through the
    effective-set resolution into ``_intersect_projects``, whose
    wildcard branch returns the requested list verbatim — handing a
    scoped read ANY project while the write path stays bounded
    (read/write asymmetry, vesma#371/#369 review).
    """
    for item in projects:
        if not item.strip():
            raise ValueError(
                f"{field_name}: blank project slug {item!r} is not allowed — "
                "it would match every untagged record (fail-closed)"
            )
        if item == "*" and not allow_wildcard:
            raise ValueError(
                f"{field_name}: '*' is not allowed here — the wildcard is a "
                "per-peer allowed_projects grant, not a shared_projects entry"
            )


class PeerConfig(BaseModel):
    """Per-peer federation ACL — Phase 1 prerequisite (contract §3.2, §6).

    ADR-0016 mandates per-peer bearer ``mnk_fed_<peer_id>_`` plus mTLS
    client cert pinned per peer, plus a per-peer ACL GATE. Each entry
    in :attr:`FederationConfig.peers` is one peer — keyed by the peer's
    A2A id (e.g. ``vesma-A``).

    Fail-closed defaults: every list field defaults to empty, which
    means "none" — never implicit "allow all". ``["*"]`` is the explicit
    wildcard. This is the contract §3.2 / §6 rule: an operator who wants
    to open a peer must say so explicitly.

    Fields:
        bearer_token_env: NAME of the environment variable holding the
            per-peer bearer token (e.g. ``VESMA_FED_PEER_A_TOKEN``).
            Per ``sensitive-data.instructions.md`` we store the NAME,
            never the value — the server reads the token from this env
            var at request time. The token format is
            ``mnk_fed_<peer_id>_<random>`` per ADR-0016.
        allowed_projects: Which projects this peer may pull. Subset
            filter applied on top of the global
            :attr:`FederationConfig.shared_projects` whitelist. Empty
            list = none (fail-closed). ``["*"]`` = all projects in
            ``shared_projects`` (explicit wildcard, not implicit).
            Blank slugs are rejected at the config boundary — an ``''``
            entry would match every untagged record in SQL.
        allowed_types: Which record types this peer may pull
            (``decision`` / ``learning`` / ``bug-pattern`` / ``rule`` /
            ``open-question`` / ``checkpoint`` / ``session``). Empty
            list = none. ``["*"]`` = all types.
        rate_limit_per_minute: Per-peer rate limit on pull requests
            (contract §8 — DDoS mitigation; slowapi is already used on
            the ``/auth/*`` surface). Default 30/min. Clamped to
            ``[1, 600]`` — below 1 is unusable, above 600 defeats the
            purpose.
        mtls_cert_fingerprint: Optional SHA-256 fingerprint of the
            peer's mTLS client cert, for pinning. If set, the server
            rejects connections whose client cert fingerprint does not
            match. If ``None``, mTLS pinning is not enforced for this
            peer (operator opts in). ADR-0016 recommends pinning for
            networked deployments.
    """

    bearer_token_env: str = Field(..., min_length=1, max_length=256)
    allowed_projects: list[str] = Field(default_factory=list)
    allowed_types: list[str] = Field(default_factory=list)
    rate_limit_per_minute: int = Field(default=30, ge=1, le=600)
    mtls_cert_fingerprint: str | None = Field(default=None, max_length=128)

    @field_validator("allowed_projects")
    @classmethod
    def _allowed_projects_no_degenerate_slugs(cls, value: list[str]) -> list[str]:
        """Reject blank slugs (``'*'`` stays legal here — documented grant)."""
        _reject_degenerate_project_slugs("PeerConfig.allowed_projects", value, allow_wildcard=True)
        return value


class MetaPollConfig(BaseModel):
    """S2 phase 2 meta-poller configuration (ADR-0021 Q10.2 poll-first).

    The poller lives in the Vesma process (ArchCom ruling Q10.1:
    orchestration in the app, the mesh is transport) and pulls each
    peer's ``federation_index`` pages by shelling out to the mesh CLI
    (``mnemos-mesh sync-meta --config <mesh.yaml> --peer <id> --json
    [--since <rev>]``), then imports the records in-process via
    :meth:`vesma.storage.sqlite_store.SQLiteStore.upsert_index_entries`.
    Metadata-only by construction: the poller never touches
    ``memories`` or the pipeline.

    Default OFF (additive): a config without the ``meta_poll`` section
    parses unchanged and the process behaves bit-for-bit as S2 phase 1.

    Fields:
        enabled: Master switch. Default ``False`` — the background
            poller task is only started (in ``vesma serve``) when
            this is explicitly set to ``true``.
        interval_seconds: Wall-clock seconds between background ticks.
            Default 300 (5 min). Clamped to ``[60, 86400]`` — below one
            minute a poller hammers the peers for no freshness gain,
            above a day it is not a poller any more.
        peers: Which peers to poll. ``"all"`` (default) = every key in
            :attr:`FederationConfig.peers`; an explicit list of peer
            A2A ids = only those (validated at the config boundary
            against the ``peers`` map — a typo'd id is a startup error,
            never a silently skipped peer). Blank ids are rejected.
        mesh_config_path: Path to the mesh ``yaml`` passed to the CLI
            via ``--config``. REQUIRED when ``enabled`` (the CLI cannot
            dial the peer leg without it) — enforced here, fail-fast at
            startup.
        mesh_bin: The mesh CLI binary to execute. Default
            ``mnemos-mesh`` (resolved via ``PATH``). An absolute path is
            the injection point used by tests to substitute a script
            double.
    """

    enabled: bool = False
    interval_seconds: int = 300
    peers: str | list[str] = "all"
    mesh_config_path: str = Field(default="", max_length=4096)
    mesh_bin: str = Field(default="mnemos-mesh", min_length=1, max_length=256)

    @field_validator("interval_seconds")
    @classmethod
    def _interval_clamped(cls, value: int) -> int:
        """Clamp the tick interval into ``[60, 86400]`` (clamp, not reject).

        An operator writing ``interval_seconds: 30`` wants a faster
        poller, not a crashed process — the value is silently clamped
        to the floor and the effective value is logged at poller start.
        """
        return max(60, min(86_400, value))

    @field_validator("peers")
    @classmethod
    def _peers_wellformed(cls, value: str | list[str]) -> str | list[str]:
        """Reject blank ids and any string form other than ``"all"``."""
        if isinstance(value, str):
            if value != "all":
                raise ValueError(
                    f"meta_poll.peers: string form must be 'all', got {value!r} "
                    "(list peer ids explicitly for a subset)"
                )
            return value
        for peer_id in value:
            if not peer_id.strip():
                raise ValueError("meta_poll.peers: blank peer id is not a valid A2A id")
        return value

    @model_validator(mode="after")
    def _enabled_requires_mesh_config(self) -> MetaPollConfig:
        """``enabled: true`` without ``mesh_config_path`` is a config error.

        The CLI invocation is built from this path; an empty value would
        surface as a per-tick subprocess failure loop instead of an
        operator-actionable message. Fail at the config boundary.
        """
        if self.enabled and not self.mesh_config_path.strip():
            raise ValueError(
                "meta_poll.enabled requires meta_poll.mesh_config_path — "
                "the mesh CLI needs the path to the peer-leg mesh yaml"
            )
        return self


class FetchConfig(BaseModel):
    """S2 lazy-fetch configuration (ADR-0021 Q10.3 chairman ruling).

    Lazy fetch is the EXPLICIT, operator-confirmed content fetch: the
    index mirror (``federation_index``, populated by the meta-poller)
    carries metadata-only rows; ``vesma fetch --id <fed-id>`` resolves
    a row's origin peer and pulls the full :class:`CompactRecord` from
    it through the mesh CLI

        <mesh_bin> fetch --config <mesh.yaml> --peer <origin> --id <fed-id> ... --json

    (the Go-track subcommand; this side codes against its JSON
    contract), then imports in-process through the very same path
    :rpc:`WriteMemory` uses. There is no auto-fetch and no loop —
    every fetch is confirmed by a human at a TTY or an explicit
    ``--yes``.

    Keys mirror :class:`MetaPollConfig` (same defaults); there is NO
    ``enabled`` switch — the section only shapes the one-shot command,
    never a background task.

    Fields:
        mesh_config_path: Path to the mesh ``yaml`` passed to the CLI
            via ``--config``. REQUIRED to run ``vesma fetch`` (the
            CLI cannot dial the peer leg without it) — enforced at the
            command boundary, not here (unlike ``meta_poll`` there is
            no ``enabled`` to gate at startup).
        mesh_bin: The mesh CLI binary to execute. Default
            ``mnemos-mesh`` (resolved via ``PATH``). An absolute path
            is the injection point used by tests to substitute a
            script double.
    """

    mesh_config_path: str = Field(default="", max_length=4096)
    mesh_bin: str = Field(default="mnemos-mesh", min_length=1, max_length=256)


class FederationConfig(BaseModel):
    """Federation (Phase 0 batch sync) configuration.

    ArchCom 2026-07-17 federation contract §3.1. This section governs
    operator-curated, offline, cron-triggered batch sync between two
    Vesma instances. It is NOT networked — transfer is out-of-band
    (rsync / scp / shared volume by the operator).

    Fields:
        shared_projects: Whitelist of project slugs eligible for sync.
            Blank slugs and ``'*'`` are rejected at the config boundary:
            ``''`` would match every untagged record in SQL, and ``'*'``
            is a per-peer ``allowed_projects`` concept — a wildcard here
            would bypass the shared-union bound on scoped reads.
            Only records whose ``project:`` tag matches a slug in this
            list are included in ``vesma sync export``. Empty list =
            no projects are eligible (sync exports nothing). The
            receiving side re-applies the same filter on import.
        moderation_mapping_ttl_hours: TTL for the per-run moderation
            mapping table (contract §2.2). The mapping is in-memory only
            and NEVER replicated (it is a leak surface). Default 24h.
            After expiry, a fresh mapping is issued on the next
            moderation run.
        moderation_refuse_threshold: Fraction of content that must be
            redacted/anonymized to trigger a ``refuse`` verdict (contract
            §2.2). Default 0.8 = 80%. If >80% of content is redacted or
            anonymized, the record is refused (no useful remainder).
        peers: Per-peer ACL map — Phase 1 prerequisite (contract §3.2,
            §6, ADR-0016). Keyed by peer A2A id (e.g. ``vesma-A``).
            Empty dict = no peers configured = the federation server
            refuses all pull requests (fail-closed). Each value is a
            :class:`PeerConfig` with the per-peer bearer token env name,
            allowed projects/types, rate limit, and optional mTLS cert
            fingerprint. ``shared_projects`` stays as the global filter;
            per-peer ``allowed_projects`` is a subset filter on top.
        access_log_path: Optional override for the B-side federation
            access log location (contract §10). When ``None`` (default)
            the log falls back to ``~/.vesma/logs/federation-access.jsonl``
            (see :data:`vesma.federation_access_log.DEFAULT_LOG_PATH`).
            Set to an absolute path (e.g. ``/data/federation-access.jsonl``)
            to place the log on a persistent volume — useful for
            containerised deployments where ``~/.vesma`` is ephemeral.
            The log is never replicated, never exported, never synced
            (leak surface, contract §10 "Gde xpahitcя").
        index_title_blocklist: Q10.9 title-regex patterns (Python ``re``,
            ``re.search`` semantics) applied to the S2 ``federation_index``
            at BOTH gates — metadata rows whose ``title`` matches any
            pattern are dropped from metadata-sync answers (export) and
            refused at upsert (import). Rationale: metadata distribution
            IS export (ADR-0021 ruling 9 — an index row is an inference
            surface). Empty list (default) = no title filtering. Each
            pattern must compile — invalid regex fails at the config
            boundary (startup fail-fast, never a silent skip).
        meta_poll: S2 phase 2 background meta-poller (ADR-0021 Q10.2
            poll-first, Q10.1 orchestration-in-app ruling). Default
            OFF; see :class:`MetaPollConfig`. Additive: configs without
            the key parse unchanged (bit-for-bit S1/phase-1 behaviour).
        fetch: S2 lazy-fetch (Q10.3) — keys for the explicit
            ``vesma fetch`` (legacy ``vesma fetch``) command: mesh CLI binary + mesh yaml
            path); see :class:`FetchConfig`. Additive; no background
            behaviour.
        agent_token_key_path: Optional override for the W3 AgentGateway
            token signing key (ADR-0018-T §3). ``None`` (default) resolves
            to ``<vesma.data_dir>/agent-token-signing.key`` — generated
            on first use with mode 0600, never leaves this host. Additive:
            configs without the key parse unchanged.
        agent_token_issuer: ``iss`` claim stamped into minted agent tokens
            (ADR-0018-T §3). Default ``"vesma"``. Informational for
            routing/audit — validation relies on the Ed25519 signature,
            not on this string.
    """

    shared_projects: list[str] = Field(default_factory=list)
    moderation_mapping_ttl_hours: int = Field(default=24, ge=1, le=168)
    moderation_refuse_threshold: float = Field(default=0.8, ge=0.0, le=1.0)
    peers: dict[str, PeerConfig] = Field(default_factory=dict)
    access_log_path: str | None = Field(default=None, max_length=4096)
    index_title_blocklist: list[str] = Field(default_factory=list, max_length=256)
    meta_poll: MetaPollConfig = Field(default_factory=MetaPollConfig)
    agent_token_key_path: str | None = Field(default=None, max_length=4096)
    agent_token_issuer: str = Field(default="vesma", min_length=1, max_length=64)
    fetch: FetchConfig = Field(default_factory=FetchConfig)

    @field_validator("shared_projects")
    @classmethod
    def _shared_projects_no_degenerate_slugs(cls, value: list[str]) -> list[str]:
        """Reject blank slugs and the ``'*'`` wildcard (per-peer-only grant).

        ``'*'`` here would bypass the shared-union bound on scoped reads
        (see :func:`_reject_degenerate_project_slugs`); blank slugs would
        match every untagged record in SQL.
        """
        _reject_degenerate_project_slugs(
            "FederationConfig.shared_projects", value, allow_wildcard=False
        )
        return value

    @field_validator("index_title_blocklist")
    @classmethod
    def _index_title_blocklist_compiles(cls, value: list[str]) -> list[str]:
        """Q10.9 title-regex gate — every pattern must be a valid regex.

        The patterns are applied at BOTH federation-index gates (serve
        and import) by :func:`vesma.compact.title_matches_blocklist`.
        A pattern that does not compile is a config error: failing at
        the config boundary (startup) instead of at sync time keeps the
        operator's blocklist intent fail-closed — a silently skipped
        pattern would quietly widen the export surface.
        """
        for pattern in value:
            if not pattern:
                raise ValueError("index_title_blocklist: blank pattern is not a valid regex")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"index_title_blocklist: pattern {pattern!r} does not compile: {exc}"
                ) from exc
        return value

    @model_validator(mode="after")
    def _meta_poll_peers_known(self) -> FederationConfig:
        """Explicit ``meta_poll.peers`` ids must exist in the ``peers`` map.

        A typo'd peer id would otherwise be a silently never-polled
        entry (the poller resolves the list verbatim). The ``"all"``
        form tracks the map by construction and needs no check.
        """
        explicit = self.meta_poll.peers
        if isinstance(explicit, list):
            unknown = [p for p in explicit if p not in self.peers]
            if unknown:
                raise ValueError(
                    f"meta_poll.peers: unknown peer id(s) {unknown} — "
                    f"configured federation.peers keys: {sorted(self.peers)}"
                )
        return self


class ScannerConfig(BaseModel):
    """Background secrets scanner configuration (Layer 2 defence-in-depth).

    ArchCom 2026-07-17 federation contract §2.2.1 — the background
    scanner periodically re-scans the whole corpus for secrets missed
    by the write-path scanner (Layer 1) and auto-tags
    ``mnemos:no-federate`` so the record is excluded from all external
    exchange. It re-uses :func:`vesma.secrets_detector.detect_secrets`
    unchanged (DRY — one source of truth for patterns).

    Fields:
        enabled: When ``False``, ``BackgroundScanner.start()`` is a
            no-op and the scanner does not run on the configured
            interval. Defaults to ``True`` (defence-in-depth is on by
            default — operators who want to disable it must do so
            explicitly).
        interval_hours: Wall-clock interval between automatic scan
            passes. Default 6h per contract §2.2.1. Clamped to
            ``[1, 168]`` — anything below 1h is wasteful, anything
            above a week defeats the purpose of catching false
            negatives in a timely manner.
        incremental: When ``True`` (default), ``run_scan`` only scans
            records whose ``created_at`` OR ``updated_at`` is newer than
            the last successful scan timestamp. When ``False``, every
            scan is a full corpus scan. The CLI ``--full`` flag forces
            ``incremental=False`` for one run.
    """

    enabled: bool = True
    interval_hours: int = Field(default=6, ge=1, le=168)
    incremental: bool = True


class MeshTCPTLSConfig(BaseModel):
    """TLS material for the optional mesh TCP leg (ADR-0019 option 1).

    Chart-facing key alignment (ADR-0019 amendment 3d): the helm values
    are ``mesh.tcp.tls.existingSecret`` — the app-side snake_case name
    is :attr:`existing_secret`. The chart mounts that Secret
    (``mnemos-core-grpc-tls``, amendment 3e: the third server-identity
    leaf under the COMMON mesh CA) and renders the three file paths
    below; the app itself only ever reads files, never the cluster API.

    Fields:
        existing_secret: NAME of the Kubernetes Secret holding the
            core-identity leaf (chart-facing, amendment 3d/3e).
            Informational for core — the process consumes only the
            mounted file paths below. Kept so the app config mirrors
            the chart values 1:1 and operators can cross-check the
            render. Empty = not deployed via the chart (compose/bare).
        cert_file: PEM file with the mnemos-core server-identity leaf
            (from the mesh CA). Mounted from the Secret above — the
            path is a deployment concern, never hardcoded.
        key_file: PEM private key matching :attr:`cert_file`.
        ca_file: PEM bundle with the mesh CA — the trust root for
            CLIENT-certificate verification on the TCP leg
            (``RequireAndVerifyClientCert``: every caller must present
            a mesh-CA certificate; anonymous TLS is rejected at the
            handshake).
    """

    existing_secret: str = Field(default="", max_length=253)
    cert_file: str = Field(default="", max_length=4096)
    key_file: str = Field(default="", max_length=4096)
    ca_file: str = Field(default="", max_length=4096)


class MeshTCPConfig(BaseModel):
    """Optional networked TCP leg for the MnemosCore gRPC server (ADR-0019).

    W2.5 dual-mode mesh: alongside the Unix-socket leg (sidecar default,
    unchanged) the same grpcio server can expose ``MnemosCore`` over TCP
    with mesh-CA mTLS — for the standalone mesh Deployment (Phase 2).
    Default OFF (amendment 3d): with ``enabled: false`` (the default)
    no TCP port is opened at all and the process behaves exactly as
    before — byte-identical render when disabled.

    Explicit choice only — no auto-fallback (ADR-0019 rejects option 2):
    the mesh binary takes an explicit ``mnemos.transport``; a config
    error on either side must surface, never be papered over by
    silently switching transports. Startup fail-fast (amendment 3c):
    a failed ``add_secure_port`` raises and crashes the process —
    silent degradation is forbidden (there is deliberately no k8s probe
    on 8790; CrashLoop is the visibility mechanism).

    Fields:
        enabled: Master switch for the TCP leg. Default ``False``.
            Requires the parent ``mesh.enabled: true`` (the gRPC server
            itself is only constructed then — validated here, at the
            config boundary, so a ``tcp.enabled`` without ``mesh.enabled``
            is an immediate config error, not a silently missing leg).
        port: TCP port to listen on. Default ``8790`` (confirmed free at
            every layer, amendment 3a). ``0`` = bind an ephemeral port
            (tests/local diagnostics only — the actual bound port is
            logged at startup and exposed on the running server).
        bind: Bind address. Default ``127.0.0.1`` — Phase 1 (sidecar
            form) per amendment 3b: loopback is not policed by
            NetworkPolicy. Phase 2 (standalone mesh) opens
            ``0.0.0.0`` plus an ingress rule in the mesh-owned
            ``mnemos-mesh-peer-allow`` — an operator action, never a
            default.
        tls: TLS material (see :class:`MeshTCPTLSConfig`). Required in
            full (leaf cert + key + mesh-CA bundle) when ``enabled`` —
            there is no plaintext TCP mode on this leg.
    """

    enabled: bool = False
    port: int = Field(default=8790, ge=0, le=65535)
    bind: str = Field(default="127.0.0.1", max_length=253)
    tls: MeshTCPTLSConfig = Field(default_factory=MeshTCPTLSConfig)

    @model_validator(mode="after")
    def _enabled_requires_tls_material(self) -> MeshTCPConfig:
        """Fail-fast at the config boundary: no TLS material, no TCP leg.

        ``tcp.enabled: true`` without all three TLS file paths is a
        config error, not a runtime surprise at server start (and
        certainly not a fallback to plaintext — that mode does not
        exist on this leg).
        """
        if self.enabled:
            missing = [
                name for name in ("cert_file", "key_file", "ca_file") if not getattr(self.tls, name)
            ]
            if missing:
                raise ValueError(
                    "mesh.tcp.tls: "
                    + ", ".join(missing)
                    + " required when mesh.tcp.enabled is true "
                    "(no plaintext TCP on this leg — ADR-0019)"
                )
        return self


#: Default directory-name globs excluded from the code-graph index
#: surface (defect 2026-10-03: an ephemeral ``wt/`` git-worktree inside
#: a registered root was walked like first-party sources — duplicate
#: symbols in the graph, re-poisoned fixtures). A bare name matches a
#: directory of that name at ANY nesting depth; an entry containing
#: ``/`` matches the repo-relative directory path (``fnmatch``
#: semantics, same as ``secret_allowlist``). The built-in
#: ``file_surface.DENY_DIRS`` always applies too; this list is the
#: operator-extensible complement.
DEFAULT_EXCLUDE_DIR_GLOBS: tuple[str, ...] = (
    "wt",  # git-worktree convention (git worktree add wt/<name>)
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    ".tox",
    ".git",
)


class CodeGraphConfig(BaseModel):
    """Project code graph indexer knobs (ADR-0032 PG-0, ArchCom 2026-09-28).

    The graph is MEMORY, not a per-process index: the sidecar
    ``code_graph.db`` (slice 1) is rebuilt from sources. PG7 fail-closed
    limits are DEFAULT ON — we learn from DeusData's default-off
    mistake (ADR-0032 §5): a breach fails the WHOLE index, no partial
    graph is ever published. The limits are ceilings the indexer checks
    BEFORE committing its transaction, so a hostile or misconfigured
    root cannot balloon the sidecar store.

    Canonical env override: ``VESMA_CODE_GRAPH__INDEX_MAX_FILES`` /
    ``VESMA_CODE_GRAPH__INDEX_MAX_SOURCE_MB`` / ``VESMA_CODE_GRAPH__AUTO_INDEX`` /
    ``VESMA_CODE_GRAPH__AUTO_REINDEX_MIN_INTERVAL_SEC`` /
    ``VESMA_CODE_GRAPH__AUTO_REGISTER_MAX_PROJECTS`` /
    ``VESMA_CODE_GRAPH__AGENT_REGISTRATION`` /
    ``VESMA_CODE_GRAPH__LITERAL_FALLBACK`` /
    ``VESMA_CODE_GRAPH__SEARCH_WALK``.

    Fields:
        enabled: Master flag for the project-graph tool surface (the
            10 graph MCP tools and the ``/graph/`` REST namespace,
            ADR-0032 §3.3). DEFAULT ON (owner decision 2026-09-28
            «graphs on by default»: ecosystem components build on the
            graphs, so they are first-class, not an opt-in). Set
            ``false`` to hide the graph from agents entirely.
        agent_registration: Whether a connected MCP agent may register
            project roots via ``vesma_register_project`` (issue #464
            P2-1). Registration IS a read-scope grant: the registered
            tree becomes indexable and its symbols/snippets readable
            through the graph tools by EVERY agent on the server. Set
            ``false`` on multi-agent or untrusted-agent deployments so
            only the operator (``vesma graph register``, CLI path)
            decides what enters the read scope; a gated attempt is
            refused AND audited (``manual-register-refused``). The
            operator/CLI call path is never gated. Default ON —
            matches the single-user stdio assumption every other
            ``code_graph`` flag is calibrated to.
        index_max_files: Hard cap on indexed files per project.
            Default 20000 (ADR-0032 §3.4).
        index_max_source_mb: Hard cap on total source bytes per
            project, MiB. Default 500 (ADR-0032 §3.4).
        beacon: The recall beacon v1 (ADR-0032 §3.5, slice 6): ONE tail
            line appended to the ``assemble_context`` output AFTER the
            budget stage — outside the budget blocks, never pinned,
            never a pipeline stage. Effective only when ``enabled`` is
            on. Default ON (it is the discovery surface for the ten
            tools; without it the graph is invisible to agents).
        watch: The ``watch_start`` poll registrar (contract §3.2
            trigger (b), slice 6): registers a light poll task INSIDE
            the server process (no daemon) that checks graph-file
            mtime+size on an adaptive interval and reindexes on actual
            changes (audit reason ``watch``). DEFAULT ON (owner
            decision 2026-09-28): the poll is inert until a project
            is EXPLICITLY registered via ``watch_start`` (it never
            seeds a first index and never runs uninvited), so the
            default costs nothing while keeping the surface usable
            without a second operator toggle.
        watch_max_registrations: Global cap on ACTIVE watch
            registrations per process (contract §3.2: per-session 1 /
            global 8 — an MCP call carries no session context, so the
            session cap is not enforceable; the global cap + manual
            ``watch_stop`` is the slice-6 binding). A registration
            beyond the cap is refused.
        watch_base_interval_sec / watch_interval_per_500_files /
        watch_max_interval_sec: The adaptive poll interval model
            (contract §3.2): ``base + (files // 500) * per_500``, capped
            — 5s base, +1s per 500 files, 60s cap. Exposed as config
            fields so tests can shrink them (injection) and operators
            can widen them; the DEFAULTS are the contract's numbers.
        auto_index: Native auto-indexing (PG-0.5, owner directive
            2026-09-29): the first contact with a project through the
            MCP dispatcher or the ``pre_llm_call`` hook emits an
            activity HINT that (a) auto-registers the project when its
            cwd carries a project marker (.git / pyproject.toml /
            package.json / go.mod / Cargo.toml) and (b) runs the
            first index / a stale reindex in the BACKGROUND on the
            shared scheduler thread — zero explicit calls, zero
            instructions. DEFAULT ON (the whole point of the
            directive); set ``false`` to fall back to the manual
            ``vesma_index_project`` / ``watch_start`` triggers only.
        auto_reindex_min_interval_sec: Per-project throttle for the
            auto path: the sidecar ``graph_meta`` stamp
            ``last_auto_action`` gates consecutive auto actions on the
            same project. Default 300s; 0 disables the throttle (test
            injection — the same discipline as the watch interval
            fields).
        auto_register_max_projects: Global cap on AUTO-registered
            projects (PG-0.5 fix-slice, PR #443 review P2-1): counted
            through the ``auto-registered by`` description marker (the
            projects table has no ``registered_by`` column — the marker
            IS the provenance). A hint past the cap is a silent skip
            with an ``auto-register-capped`` audit row, never an error
            to the caller; operator-registered projects and root-reuse
            of an existing project never count against the cap.
        secret_allowlist: Repo-relative path globs (``fnmatch``
            semantics, issue #449) whose files SKIP poison-marking at
            index time — the operator's escape hatch for known-fake
            secret fixtures (test data, docs samples) that would
            otherwise be poisoned forever by PG3. The file is still
            indexed normally; only the ``secret-detected`` marking is
            skipped. On every index call a previously-poisoned path
            that now matches the allowlist is UN-poisoned — removed
            from the sidecar set with an ``allowlist-unpoison`` audit
            row, never silently. Default ``[]`` keeps PG3
            byte-identical. Env override takes a JSON array:
            ``VESMA_CODE_GRAPH__SECRET_ALLOWLIST='["tests/fixtures/**"]'``.
        literal_fallback: Hybrid search_graph literal-content fallback
            (wave W-H, owner directive 2026-10-03): when a symbol search
            returns ZERO graph hits, a bounded READ-ONLY case-insensitive
            substring scan of the REGISTERED root answers with
            ``match_kind: "literal"`` rows (path/line/snippet) on top of
            the empty symbol result, marked ``fallback_used: true``. The
            scan reuses the indexer surface denylists, never follows
            symlinks, skips binaries, and is hard-capped (file count,
            1 MiB per file, ~2s wall clock); every issued row passes the
            same PG4 secrets detector as snippet issuance — findings are
            dropped, never issued raw — and poisoned paths (PG3) never
            issue content. Default ON; set ``false`` to keep
            ``search_graph`` symbol-only. Env override:
            ``VESMA_CODE_GRAPH__LITERAL_FALLBACK``.
        search_walk: The separate ``walk`` section of ``search_graph``
            (PG-1 M2, ADR-0038 conditions 2/3/7/8; card
            ``vesma-pg1-walk-m2-section``). When ON, every
            ``search_graph`` call ALSO walks the graph neighbourhood of
            the symbol hits (direction in+out from every hit, the
            default edge kinds CALLS/IMPORTS/INHERITS/USES/INVOKES/
            HANDLES, quota ``k = min(ceil(limit/5), limit//2)`` origins,
            the walker caps fanout 32 / total work 512 standing
            INDEPENDENTLY of k) and answers with a SEPARATE ``walk``
            section — PG1 metadata rows only (no signatures), never
            mixed into ``results``, present ONLY when it fired
            (absent-when-empty, the ``fallback_used`` precedent);
            flag-off responses stay byte-identical to the pre-M2 shape.
            The walk carries the graph ``epoch`` (condition 6: freshness
            rides the payload, no TTL cache) and writes its own
            ``search-walk`` audit row with the token-economics pair
            ``out_tokens`` / ``avoided_bytes`` (condition 7). Default
            OFF — the flag-off period is the «search + read» baseline
            the verdict metric compares against (condition 8); the
            operator turns it on deliberately. Env override:
            ``VESMA_CODE_GRAPH__SEARCH_WALK``.
        exclude_globs: Directory-name globs excluded from the index
            surface ON TOP of the built-in ``file_surface.DENY_DIRS``
            denylist (defect 2026-10-03: a ``wt/`` git-worktree inside
            a registered root was indexed like first-party sources —
            376→746 duplicated files, re-poisoned fixtures). A bare
            name (``"wt"``) matches a directory of that name at ANY
            nesting depth; an entry containing ``/`` matches the
            repo-relative directory path (``fnmatch`` semantics, same
            as ``secret_allowlist``). Setting the field REPLACES the
            default list (``DEFAULT_EXCLUDE_DIR_GLOBS``); the built-in
            ``DENY_DIRS`` still applies and cannot be lifted —
            ``.git``/``wt``/``node_modules`` & co. are never first-party
            sources. Env override takes a JSON array:
            ``VESMA_CODE_GRAPH__EXCLUDE_GLOBS='["wt", "gen/**"]'``.
    """

    enabled: bool = True
    # Issue #464 P2-1: agent-initiated registration is a read-scope grant —
    # gated separately from the master flag so a multi-agent deployment can
    # keep the graph readable while reserving registration to the operator
    # (``vesma graph register``). Default ON (single-user stdio assumption).
    agent_registration: bool = True
    index_max_files: int = Field(default=20_000, ge=1)
    index_max_source_mb: int = Field(default=500, ge=1)
    # Issue #449: fnmatch globs over repo-relative paths — matching files
    # skip PG3 poison-marking at index time (still indexed normally) and a
    # previously-poisoned matching path is un-poisoned on the next index
    # call (audited, reason ``allowlist-unpoison``). Default [] = today's
    # PG3 «habcegda» semantics, byte-identical.
    secret_allowlist: list[str] = Field(default_factory=list)
    # Defect 2026-10-03: ephemeral directories (git worktrees, venvs,
    # build output, dependency trees) are never first-party sources.
    # Defaults to DEFAULT_EXCLUDE_DIR_GLOBS; replacing the list does
    # NOT lift the built-in file_surface.DENY_DIRS (defense in depth).
    exclude_globs: list[str] = Field(default_factory=lambda: list(DEFAULT_EXCLUDE_DIR_GLOBS))
    beacon: bool = True
    # W-H hybrid search: literal-content fallback on an EMPTY symbol
    # result (read-only bounded scan of the registered root; PG4-redacted
    # rows). Default ON; false keeps search_graph symbol-only.
    literal_fallback: bool = True
    # PG-1 M2 (ADR-0038): the separate `walk` section of search_graph.
    # Default OFF — the flag-off period is the «search + read» baseline
    # the token-economics verdict compares against; the operator opts in.
    search_walk: bool = False
    # PG-1 repo-map (ADR-0032 §6/§8, consumption wave, owner directive
    # 2026-12-11): the compact project map injected into assemble_context
    # in its OWN hard sub-budget. Headroom discipline (ADR-0030 §B.3
    # reserved-quota pattern): the section rides OUTSIDE the memory
    # budget blocks — flag-off keeps the assembly byte-identical; the
    # flag-on cost is bounded by the budget knob below, never by store
    # state. Default ON — the consumption surface the wave feeds (same
    # precedent as the beacon: the discovery surface is default-on).
    repo_map: bool = True
    # The repo-map hard sub-budget, tokens. The ADR contract range is
    # 200-400 (default 300); the section body fits in the remainder
    # after the wrapper, whole-line drops, never mid-line.
    repo_map_budget_tokens: int = Field(default=300, ge=100, le=400)
    # Graph-tool palette (card 9b7f2772, consumption wave N4): the
    # project's tool set — CLI commands, MCP tools, Make targets,
    # scripts, REST-route count — as the repo-map's sibling section in
    # assemble_context, its OWN hard sub-budget (the ADR-0030 §B.3
    # reserved-quota headroom pattern; rides OUTSIDE the memory budget
    # blocks). Source precedence (W7, card 4a80aa51): a
    # docs/project/palette.md in the registered root replaces the
    # graph-derived body under the SAME flag; the graph fallback stays
    # index-driven (the manifest/MCP slices enter the graph at INDEX
    # time). Default OFF — flag-off keeps the assembly byte-identical
    # (the conservative default for a new surface; flip after the live
    # acceptance run).
    tool_palette: bool = False
    # The tool-palette hard sub-budget, tokens (the ADR contract range
    # 200-400, default 300); whole-line drops, never mid-line.
    tool_palette_budget_tokens: int = Field(default=300, ge=100, le=400)
    watch: bool = True
    auto_index: bool = True
    auto_reindex_min_interval_sec: float = Field(default=300.0, ge=0.0)
    auto_register_max_projects: int = Field(default=64, ge=1)
    watch_max_registrations: int = Field(default=8, ge=1)
    watch_base_interval_sec: float = Field(default=5.0, ge=0.01)
    watch_interval_per_500_files: float = Field(default=1.0, ge=0.0)
    watch_max_interval_sec: float = Field(default=60.0, ge=0.1)


class ResilienceSignageConfig(BaseModel):
    """ADR-0051 signage knobs (``resilience.degraded.signage.*``)."""

    model_config = ConfigDict(extra="forbid")

    # The repeat-cadence of the degraded log line after the entry WARN
    # (ADR-0051: WARN on entering DEGRADED, then every 15 m with the age
    # and the TTL remainder). Accepts the systemd-style grammar ("15m")
    # or plain seconds (int) — normalized to seconds by the validator.
    log_interval: int = Field(default=900, ge=60)

    @field_validator("log_interval", mode="before")
    @classmethod
    def _duration_grammar(cls, value: Any) -> Any:
        from vesma.resilience import parse_duration

        if isinstance(value, str):
            return parse_duration(value)
        return value


class ResilienceDegradedConfig(BaseModel):
    """ADR-0051 degraded-mode knobs (``resilience.degraded.*``).

    FAIL-CLOSED by contract: ``enabled`` and ``max_duration`` are BOTH
    required — a section that names one and forgets the other refuses
    to load (the owner's directive: the TTL must be a declared value,
    never an invented default), and the WHOLE ``resilience.degraded``
    section being absent means the deployment runs refuse-writes (the
    front boots with a loud line and never spools; DR-24 reports the
    posture as an info line).

    ``extra="forbid"`` — the rest of the plane's fail-closed posture
    (a typo'd knob name must not silently fall back to a default).
    """

    model_config = ConfigDict(extra="forbid")

    # The explicit posture key (§7.5: «яbhый klюч»). True = the front
    # spools writes while the core is unreachable; False = refuse-writes
    # (the W2 behavior: the honest 503).
    enabled: bool
    # THE mandatory TTL (the owner's directive; the documented
    # recommendation is 7d — config.example.yaml carries it). Accepts
    # the systemd-style grammar ("7d") or plain seconds; normalized to
    # seconds by the validator. There is deliberately NO field default.
    max_duration: int
    # Probe cadence while degraded (ADR-0051: 30 s; the backoff below
    # grows it toward its ceiling).
    poll_interval: int = Field(default=30, ge=1)
    # Consecutive failed probes that flip HEALTHY → DEGRADED.
    probe_failure_threshold: int = Field(default=3, ge=1)
    # The probe backoff ceiling (ADR-0051: 10 m).
    backoff_max: int = Field(default=600, ge=1)
    # The spool byte quota (ADR-0051: 1 GiB; exhaustion ⇒ BLOCKED_WRITES).
    spool_max_bytes: int = Field(
        default=1024 * 1024 * 1024,
        ge=1024,
    )
    signage: ResilienceSignageConfig = Field(default_factory=ResilienceSignageConfig)
    # The out-of-machine escalation channel (§7.4: the webhook fires on
    # entering DEGRADED and on the 80% TTL crossing, best-effort with a
    # 5 s timeout — a dead webhook never blocks the machine). None =
    # no webhook (in-machine signage only).
    notify_url: str | None = Field(default=None, max_length=2048)

    @field_validator("max_duration", "poll_interval", "backoff_max", mode="before")
    @classmethod
    def _duration_grammar(cls, value: Any) -> Any:
        from vesma.resilience import parse_duration

        if isinstance(value, str):
            return parse_duration(value)
        return value

    @field_validator("notify_url")
    @classmethod
    def _notify_url_scheme(cls, value: str | None) -> str | None:
        """Only http(s) notify targets (the webhook POSTs there; an
        accidentally-configured file:// or unknown scheme refuses)."""
        if value is None:
            return value
        from urllib.parse import urlsplit

        scheme = urlsplit(value).scheme.lower()
        if scheme not in ("http", "https"):
            raise ValueError(
                f"resilience.degraded.notify_url must be an http(s) URL, got scheme {scheme!r}"
            )
        return value


class ResilienceConfig(BaseModel):
    """ADR-0051 — the resilience plane config (``resilience.*``).

    ``degraded`` absent (the default) = the deployment runs REFUSE-WRITES:
    the front boots with a loud line and never spools; DR-24 reports the
    posture. Present-but-incomplete refuses the whole config (fail-closed
    — see :class:`ResilienceDegradedConfig`).
    """

    model_config = ConfigDict(extra="forbid")

    degraded: ResilienceDegradedConfig | None = None


class CodeModeConfig(BaseModel):
    """CodeMode track configuration (spec 2026-12-01, fopmyla A-8 ratified).

    The ratified enablement formula (A-8, owner word 2026-12-01):

    * ``enabled=True`` (DEFAULT) — the SHADOW plane is always on: the
      wave-0 telemetry (``codemode_events``, ``codemode_coverage``,
      the M10 raw-context diagnostics) is collected on live traffic
      while agents' answers stay byte-identical (A-6: shadow
      observes, never modifies). Setting ``false`` stops the shadow
      collection entirely (no events, no coverage rows) — the kill
      switch for the observability plane;
    * ``execution_stage`` — the EXECUTION stage MASTER switch. Wave 0
      pinned the literal to ``"off"``; the enablement slice widens it
      to ``"off" | "on"`` (owner directive 2026-12-03: enable on live
      traffic and decide keep/fix/fail on the metrics — the A/B
      prep-reg stage before enablement is cancelled; the A-7
      savings-print rule remains a REPORTING constraint). The default
      stays ``"off"`` — fail-closed: the stage executes for NOBODY
      until an operator flips the master switch. Any other value is a
      config LOADING error (fail at the boundary, never a half-armed
      stage).
    * ``enabled_agents`` — the per-agent allowlist: ``agent_id``
      values of the W3 identity namespace (:mod:`vesma.mcp_namespace`).
      The stage executes for agent X ⟺ ``enabled`` is true AND
      ``execution_stage == "on"`` AND X ∈ ``enabled_agents`` (the
      acceptance matrix of the enablement slice — the list gates even
      with the master switch on, so every other agent keeps the
      fallback as its path). The identity comes from the per-request
      contextvar: an unknown/absent identity never executes
      (fail-closed). Bad entries (empty, whitespace, duplicates) are a
      config LOADING error, not a silent no-match.

    Read-only posture of the shadow plane: enabling shadow requires
    nothing else (spec §8) and no config-guard pair is needed — there
    is no side-effecting write the flag could unlock (the CCR-pair
    precedent applies to stages that WRITE; the shadow plane writes
    telemetry only). The EXECUTION unlock above is deliberately
    narrower: the enforcement (caps, allowlist default-DENY, secret
    scan, kill switch, journal) lives in the bridge, not the config —
    the policy only chooses WHO enters the enforcement path.
    """

    # A-8 (a): ON = shadow always. Canonical env override:
    # VESMA_CODEMODE__ENABLED=false.
    enabled: bool = True
    # A-8 (b): the execution stage master switch — "on" ARMS the stage;
    # the per-agent allowlist below still gates WHO executes.
    # Canonical env override: VESMA_CODEMODE__EXECUTION_STAGE=on.
    execution_stage: Literal["off", "on"] = "off"
    # The per-agent execution allowlist (W3 identity agent_ids). Exact
    # string match against the request identity — no normalization: a
    # config typo must DENY (fallback envelope), never broaden the
    # policy. Canonical env override: a JSON array, e.g.
    # VESMA_CODEMODE__ENABLED_AGENTS='["zcode"]'.
    enabled_agents: list[str] = Field(default_factory=list)

    @field_validator("enabled_agents")
    @classmethod
    def _enabled_agents_are_clean_identities(cls, value: list[str]) -> list[str]:
        """Boundary hygiene for the allowlist (fail at load, fail loud).

        Entries are identity slugs: non-empty, no surrounding or inner
        whitespace, unique. A dirtier value would silently never match
        the exact-match policy — that class of config bug must be a
        LOADING error, not a mysterious per-agent fallback.
        """
        for entry in value:
            if not entry or entry != entry.strip() or any(ch.isspace() for ch in entry):
                raise ValueError(f"enabled_agents entries must be bare agent slugs, got {entry!r}")
        if len(set(value)) != len(value):
            raise ValueError("enabled_agents entries must be unique")
        return value

    # ── wave 1 (vesma_code MVP): sandbox runtime + caps. The deno
    # binary is NOT in the wheel (spec §4.1) — its absolute path comes
    # from config/env (VESMA_CODEMODE__SANDBOX_DENO_PATH); empty = the
    # sandbox is UNAVAILABLE and vesma_code fails closed with the
    # sandbox_missing fallback envelope (never an install error).
    sandbox_deno_path: str = ""
    # The runtime pin — sha256 of the BINARY (cascade review correction
    # (v)); default is the ratified deno 2.9.8 binary hash. A mismatch
    # is the same fail-closed fallback (A-8 (v)), never a kernel crash.
    sandbox_deno_sha256: str = "368bca08999e02c6911b8f248167b582276b1f547db5712b6e736d7eda1dbda7"
    # Caps (A-1 start values; the corridor numbers are preregistered
    # separately — never import metric thresholds from here).
    wall_time_sec: int = Field(default=30, ge=1, le=120)
    per_call_timeout_sec: int = Field(default=10, ge=1, le=60)
    max_steps: int = Field(default=200, ge=1, le=10_000)
    # The process memory cap: the v8 old-space limit for the runtime.
    v8_max_old_space_mb: int = Field(default=256, ge=32, le=4096)
    # ── wave 2 (mutation circuit + batch executor): the idempotency
    # cache (the anti-zombie rule «verb+args → the same answer»),
    # the batch-op budget and the M6 corridor DRAFT thresholds.
    # Idempotency cache: 0 disables the cache entirely; entries expire
    # after the TTL and the store is bounded (oldest evicted). Mutations
    # are cached ONLY where the semantics allow (pure/deterministic
    # payloads — the per-verb policy lives in the bridge).
    cache_ttl_sec: int = Field(default=120, ge=0, le=3600)
    cache_max_entries: int = Field(default=256, ge=1, le=10_000)
    # The batch envelope (the «1-3 messages» server half): max
    # operations per batch call.
    max_batch_ops: int = Field(default=50, ge=1, le=1_000)
    # M6 corridor autostop — DRAFT values (deliberate: documented as
    # draft in the spec sense, NOT a ratified gate; the real numbers
    # return to the owner after the shadow line per the prereg rule).
    # Zombie anomaly = in-run repeats of the SAME verb+args key (a loop
    # inside one program) over the window; cap overrun = runs aborted
    # by any cap over the window. Breaching either stops the EXECUTION
    # stage (a policy stop — fallback envelopes with the
    # ``m6_stage_stop`` stop reason; NOT the security kill switch).
    m6_zombie_max_per_window: int = Field(default=10, ge=1, le=100_000)
    m6_cap_overrun_max_per_window: int = Field(default=20, ge=1, le=100_000)
    m6_window_sec: int = Field(default=300, ge=10, le=3600)
    # ── B1.3 (ADR-0053 §Контролы B п.3): the n↔m channel-completeness
    # reconciliation tick — how often the manager job sums the client
    # n-signals vs the server-processed tool_call+fallback rows and
    # writes the verdict row (drift > max(3, 5% of n) → WARNING; the
    # kill switch itself stays MANUAL, the job never stops the hooks).
    # The design window is 900-1200 s (the drift alarm must lag minutes,
    # not seconds); canonical env override:
    # VESMA_CODEMODE__CHANNEL_RECONCILE_INTERVAL_SEC=1200.
    channel_reconcile_interval_sec: int = Field(default=900, ge=900, le=1200)


class VitalsConfig(BaseModel):
    """Passive assemble metrics into the vitals sidecar (ADR-0026).

    Phase A of the memory-value observability track (ArchCom core
    ``7ec9dda3``; implementation developed in the mnemos-vitals repo,
    vendored under ``vesma.metrics``). Default-on in local-first: a
    local attacker holding the sidecar already holds the main store
    with full content, so collection adds no exposure.

    The collection boundaries are EXHAUSTIVE: the MCP
    ``vesma_assemble_context`` handler and the ``pre_llm_call`` hook.
    REST ``POST /context/assemble`` is deliberately NOT a boundary —
    it is the multi-principal surface C3 exists to protect; do not add
    collection there without revisiting C3.
    """

    enabled: bool = True
    # C3 config-lint: per-request rows carry a session column; under
    # api.auth_enabled=true (multi-principal) collection refuses to
    # start without this explicit acknowledgement. The server keeps
    # running without metrics — refusal, never a crash.
    ack_session_collection: bool = False
    # C4: nightly DELETE + VACUUM cadence for the sidecar (TTLs are
    # born-final: verb 30d, hourly rollup 400d, assemble family 90d).
    retention_interval_sec: int = Field(default=24 * 3600, ge=3600)


class AwarenessConfig(BaseModel):
    """Native awareness heartbeat (ADR-0035, W2a wave 0 — shadow).

    The owner's «oko/poй» delivery contour: a delta-gated, observed-only
    awareness tail appended to MCP tool responses through the single
    ``call_tool`` injection point. The mode ladder is the committee's
    shadow → canary → default-on phasing; the DEFAULT ``off`` is the
    kill switch — with it, engine behaviour is byte-identical to the
    pre-ADR-0035 build (pinned by CI).
    """

    # off | shadow | canary | on.
    #   * "off" (default) — the whole contour is inert: no probe, no
    #     cursor, no events, no tail. Kill switch.
    #   * "shadow" — compose + events in the metrics sidecar, NOTHING
    #     rendered (wave 0: the measuring wave whose gates decide canary).
    #   * "canary"/"on" — the envelope renders as the last TextContent
    #     (covered by tests; not enabled in production until the wave 0/1
    #     gates close green).
    # Canonical env override:
    # VESMA_AWARENESS__NATIVE_HEARTBEAT_MODE=shadow.
    native_heartbeat_mode: Literal["off", "shadow", "canary", "on"] = "off"
    # C14 rate cap: heartbeat compositions per (project, agent) per minute,
    # in-process sliding window (the _picture_rate_limit pattern; the key
    # carries NO session — session churn must not reopen the window). 0
    # disables. Over-limit suppresses the tail with a heartbeat_suppressed
    # {rate_cap} event — never an error, never a shape break.
    # Canonical env override:
    # VESMA_AWARENESS__HEARTBEAT_RATE_LIMIT_PER_MINUTE=0.
    heartbeat_rate_limit_per_minute: int = Field(default=30, ge=0, le=10_000)


class HealthCheckConfig(BaseModel):
    """Systematic health-check probes (wave 5a3651de, ``vesma health check``).

    Governs the probe registry in :mod:`vesma.health` — what runs, how
    long each probe may take, and which side effects (history rows,
    memory snapshot cards) a run leaves behind. The probes themselves
    are in-process over the manager/sdk; a run writes NOTHING to memory
    except the store-roundtrip probe's own tagged row (deleted in
    ``finally``) and — when enabled — one snapshot summary card.

    Canonical env override: ``VESMA_HEALTH_CHECK__TIMEOUT_S`` /
    ``VESMA_HEALTH_CHECK__SNAPSHOT_PROJECT`` / …
    """

    # Master switch for the whole surface. ``false`` makes
    # `vesma health check` refuse with a clean usage error (exit 2) —
    # the operator disabled the surface, the command must not run it
    # silently.
    enabled: bool = True
    # Write every run into the metrics store (Leg B wires the writer;
    # the knob exists from day one so the config surface is stable).
    store_history: bool = True
    # Write ONE summary card into memory after every run (the periodic
    # snapshot; ``vesma health check --snapshot`` forces it for one run).
    snapshot_to_memory: bool = False
    # Project tag for the snapshot card (the probe's own rows use it
    # too, so a health run's writes are project-scoped and recallable).
    snapshot_project: str = "vesma"
    # Per-probe wall-clock bound, seconds. A probe exceeding it becomes
    # a FAIL result ("timed out") — bounded best-effort-by-abandonment,
    # never a hang.
    timeout_s: float = Field(default=10.0, gt=0)
    # Per-probe toggle, keyed by registry probe id. ``{}`` = every probe
    # at its registry default (all on). A probe mapped to ``false`` is
    # ABSENT from the run's report (it did not run — not a SKIP). An
    # unknown key is a LOUD config error (validated below) — a typo'd id
    # must never silently disable the probe the operator thinks they
    # disabled (and never silently enable nothing).
    probes: dict[str, bool] = Field(default_factory=dict)

    @field_validator("probes")
    @classmethod
    def _probes_are_known_ids(cls, value: dict[str, bool]) -> dict[str, bool]:
        """Refuse unknown probe ids LOUDLY at config-validation time."""
        from vesma.health.registry import validate_probe_ids

        validate_probe_ids(value)
        return value


class UpdatesConfig(BaseModel):
    """Update-check configuration (issue #445).

    The check is quiet by design: one stdlib GET of the PyPI version
    manifest (3s timeout, no telemetry), answered from a 24h disk cache
    (``<data_dir>/update-check.json``) and surfaced in ``vesma_stats``,
    the ``vesma --version`` stderr hint, and one INFO line at server
    start. See ``vesma.updates`` for the full contract.

    The env override ``VESMA_UPDATES_CHECK=off`` disables the check
    INDEPENDENTLY of this section (a hard kill switch that works even
    when the config cannot be loaded).
    """

    # Default ON (owner directive 2026-10-01: components must report new
    # versions). Set false (or ``VESMA_UPDATES__CHECK_ENABLED=false``)
    # to stop all version checks.
    check_enabled: bool = True


def _default_mesh_socket_path() -> str:
    """Platform default for the mnemos-mesh Unix socket (portability F4).

    Linux keeps the historical ``/run/mnemos/core.sock`` (systemd-tmpfiles
    convention) — prod behavior is byte-identical. Every other unix
    (macOS, BSD) has no ``/run/mnemos``: the default falls back into the
    user-owned ``~/.vesma/run/`` so a default-config mesh actually binds
    instead of dying on ``parent.mkdir`` PermissionError.
    """
    if sys.platform == "linux":
        return "/run/mnemos/core.sock"
    return str(Path.home() / ".vesma" / "run" / "core.sock")


class MeshConfig(BaseModel):
    """mnemos-mesh gRPC client configuration (Phase 3, issue #105 M3).

    ArchCom 2026-07-17 federation contract §3.1. This section governs the
    Python gRPC client (:class:`vesma.mesh_client.MeshClient`) that talks
    to the ``mnemos-mesh`` Go binary over a Unix socket. The mesh is a
    dumb transport (criterion 1); moderation and storage stay in Python
    (criterion 2/11). This section is OFF by default — an operator opts in
    by setting ``enabled: true`` after deploying the mesh binary.

    Fields:
        socket_path: Filesystem path to the ``mnemos-mesh`` Unix socket.
            The mesh binary creates the socket; Vesma connects to it.
            Platform default (:func:`_default_mesh_socket_path`):
            ``/run/mnemos/core.sock`` on Linux (systemd-tmpfiles convention
            for runtime sockets owned by the vesma user), ``~/.vesma/run/
            core.sock`` elsewhere (macOS/BSD have no ``/run/mnemos``).
        enabled: Master switch. When ``False`` (default), :class:`MeshClient`
            is not constructed and the MCP/HTTP paths do not attempt to
            talk to the mesh. Operators enable it after deploying the mesh.
        timeout_s: Per-RPC deadline in seconds. Short enough that a dead
            mesh is noticed quickly, long enough for a local Unix-socket
            round trip. Default 2.0s.
        socket_group_access: Grant group read/write on the Unix socket
            (and group rwx on its parent dir) so a mesh binary running as
            a DIFFERENT uid but the SAME gid can dial it. For deployments
            where the socket dir is a shared volume whose group ownership
            is already solved outside the process (Kubernetes fsGroup,
            compose ``user: <uid>:<gid>``). When ``False`` (default) the
            socket is ``0600`` and the dir ``0700`` — vesma user only.
            Additive (W2 native serve wiring): existing configs behave
            exactly as before.
        tcp: Optional networked TCP leg on the SAME grpcio server
            (ADR-0019 option 1, W2.5). Default OFF — see
            :class:`MeshTCPConfig`. Additive: existing configs (no
            ``tcp:`` section) parse unchanged and open no TCP port.
    """

    socket_path: str = Field(default_factory=_default_mesh_socket_path)
    enabled: bool = False
    timeout_s: float = Field(default=2.0, gt=0.0, le=60.0)
    socket_group_access: bool = False
    tcp: MeshTCPConfig = Field(default_factory=MeshTCPConfig)

    @model_validator(mode="after")
    def _tcp_requires_master_switch(self) -> MeshConfig:
        """``mesh.tcp.enabled`` without ``mesh.enabled`` is a config error.

        The MnemosCore gRPC server (both legs) is only constructed when
        ``mesh.enabled`` is true; a TCP-only opt-in would therefore be a
        silently missing leg. Reject it at the config boundary with a
        message that names the fix.
        """
        if self.tcp.enabled and not self.enabled:
            raise ValueError(
                "mesh.tcp.enabled requires mesh.enabled: true — the gRPC server "
                "(both the Unix-socket and the TCP leg) only starts under the "
                "mesh master switch"
            )
        return self


# ── Env prefix: canonical ``VESMA_`` only ─────────────────────────────────────
#
# Owner directive (train 5.3.0): the product end-state is ``vesma``-branded,
# so the settings prefix is ``VESMA_``. 6.0.0 ends the #471 dual-read period:
# the deprecated ``VESMARO_*``/``MNEMOS_*`` spellings are no longer honoured —
# an export of only a deprecated name now falls through to the field default
# (or errors for required fields), NOT to a silent legacy read. Per-field
# precedence (high → low; sources deep-merge):
#
#   config.yaml (init kwargs) > VESMA_ env > #139 short aliases (VESMA_) >
#   VESMA_ .env > field defaults.

_ENV_PREFIX_CANONICAL: Final[str] = "VESMA_"


# ── Issue #139: short env-name compatibility ─────────────────────────────────
#
# ``Settings`` maps env vars with the canonical ``VESMA_`` prefix + ``__``
# nesting, so the canonical names for the nested ``vesma`` section fields are
# ``VESMA_VESMA__DATA_DIR`` / ``VESMA_VESMA__VAULT_PATH``. Historically the
# repo docs and ``scripts/mcp-setup.sh`` advertised the shorter
# ``VESMA_DATA_DIR`` / ``VESMA_VAULT__VAULT_PATH`` forms, which
# pydantic-settings silently ignores (no matching field). The mapping below
# restores those two short names as compatibility aliases. Scope is
# deliberately fixed to these two — this is NOT a general renaming engine.
# The pre-5.3 ``VESMARO_`` spellings of both names are retired with the rest
# of the deprecated prefixes in 6.0.0 and no longer read.

_ENV_COMPAT_ALIASES: Final[dict[str, tuple[str, str]]] = {
    # short env name              -> (settings section, field)
    "VESMA_DATA_DIR": ("vesma", "data_dir"),
    "VESMA_VAULT__VAULT_PATH": ("vesma", "vault_path"),
}


class _EnvCompatAliasSettingsSource(PydanticBaseSettingsSource):
    """Settings source mapping short env names (#139) to nested fields.

    Reads the process environment (NOT ``.env`` files — that is a separate,
    lower-priority source) on every call, so each ``Settings()`` construction
    observes the current ``os.environ``. Empty-string values are treated as
    unset.
    """

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        # Not consulted by the source-merge machinery (only __call__ is);
        # required by the PydanticBaseSettingsSource ABC.
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        data: dict[str, dict[str, Any]] = {}
        for alias, (section, field_name) in _ENV_COMPAT_ALIASES.items():
            value = os.environ.get(alias, "")
            if value:
                data.setdefault(section, {})[field_name] = value
        return data


class _GuardedDotEnvSettingsSource(DotEnvSettingsSource):
    """Dotenv source that degrades an UNREADABLE ``.env`` to "absent".

    pydantic-settings stats every ``env_file`` before reading it, and
    pathlib re-raises permission errors from ``is_file()`` — so with a
    NON-TRAVERSABLE working directory the bare ``stat(".env")`` raised
    ``PermissionError`` and the whole ``Settings()`` construction
    crashed (card ``4c8a0cbe``, defect leg (b), the 2026-10-28 field
    incident: the system-profile daemon died at startup instead of just
    skipping the OPTIONAL dotenv source). Permission-class failures
    during the dotenv read degrade to "no file contributed" here with a
    warning log; every other error class stays loud.
    """

    def _read_env_files(self) -> Mapping[str, str | None]:
        try:
            return super()._read_env_files()
        except PermissionError as exc:
            logger.warning(
                "dotenv source: env file %r is unreadable (%s) — treating it as absent",
                self.env_file,
                exc,
            )
            return {}


class Settings(BaseSettings):
    vesma: VesmaConfig = VesmaConfig()
    embedding: EmbeddingConfig = EmbeddingConfig()
    search: SearchConfig = SearchConfig()
    api: ApiConfig = ApiConfig()
    mcp: McpConfig = McpConfig()
    watcher: WatcherConfig = WatcherConfig()
    llm: LLMConfig = LLMConfig()
    automation: AutomationConfig = AutomationConfig()
    runtime: RuntimeConfig = RuntimeConfig()
    ccr: CCRConfig = CCRConfig()
    hooks: HooksConfig = HooksConfig()
    lanes: LanesConfig = LanesConfig()
    sectors: SectorsConfig = SectorsConfig()
    session_ledger: SessionLedgerConfig = SessionLedgerConfig()
    cache_aligner: CacheAlignerConfig = CacheAlignerConfig()
    output_style: OutputStyleConfig = OutputStyleConfig()
    federation: FederationConfig = FederationConfig()
    scanner: ScannerConfig = ScannerConfig()
    mesh: MeshConfig = MeshConfig()
    resilience: ResilienceConfig = ResilienceConfig()
    code_graph: CodeGraphConfig = CodeGraphConfig()
    vitals: VitalsConfig = VitalsConfig()
    codemode: CodeModeConfig = CodeModeConfig()
    updates: UpdatesConfig = Field(default_factory=UpdatesConfig)
    awareness: AwarenessConfig = AwarenessConfig()
    health_check: HealthCheckConfig = HealthCheckConfig()
    logging: LoggingConfig = LoggingConfig()
    # M5: declarative policy rules (loaded from YAML or set programmatically)
    policies: dict[str, Any] = Field(default_factory=dict)
    # Per-component config overrides (``components:`` section): each key is a
    # component name from components.d, each value is the config mapping the
    # supervisor validates against that component's manifest schema (CM §3.9,
    # fail-closed) and delivers to the component before its factory runs.
    components: dict[str, dict[str, Any]] = Field(default_factory=dict)

    model_config = {
        # Canonical ``VESMA_`` prefix only (6.0.0 retired the #471 dual-read
        # period: ``VESMARO_*``/``MNEMOS_*`` spellings are no longer honoured).
        "env_prefix": _ENV_PREFIX_CANONICAL,
        "env_nested_delimiter": "__",
        # NOTE (card 4c8a0cbe): ``env_file`` is deliberately NOT set here.
        # pydantic-settings EAGERLY loads the dotenv file in the DEFAULT
        # source's constructor (EnvSettingsSource.__init__ →
        # _load_env_vars), BEFORE ``settings_customise_sources`` runs — an
        # env_file on model_config would crash ``Settings()`` on a bare
        # stat(".env") under a non-traversable CWD before the guarded
        # source below could ever intercept. The .env file is wired
        # EXPLICITLY into ``_GuardedDotEnvSettingsSource`` instead.
        "dotenv_filtering": "only_existing",
    }

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Insert the #139 short-alias source between env and dotenv sources.

        Resulting precedence for any nested field (high → low; sources
        deep-merge, so higher priority wins per field):

        1. Init kwargs — ``load_settings()`` passes the YAML config file here,
           so an explicit file value beats env vars. This mirrors the
           pre-existing pydantic-settings behaviour of canonical names
           (verified against pydantic-settings 2.14.2: init > env).
        2. Env: ``VESMA_<SECTION>__<FIELD>`` (e.g.
           ``VESMA_VESMA__DATA_DIR`` / ``VESMA_VESMA__VAULT_PATH``).
        3. Short alias (this source): ``VESMA_DATA_DIR`` /
           ``VESMA_VAULT__VAULT_PATH`` — honoured only when neither the file
           nor a canonical name provides the field. A short alias therefore
           never overrides an explicit config-file value and never wins
           against a canonical name; it only fills the gap that previously
           fell through to the defaults.
        4. ``.env`` entries: ``VESMA_*``.
        5. Field defaults.
        """
        return (
            init_settings,
            env_settings,
            _EnvCompatAliasSettingsSource(settings_cls),
            # The guarded dotenv source (card 4c8a0cbe): explicit env_file
            # wiring — the model_config deliberately carries none (see the
            # note there), and this construction order is what keeps the
            # eager dotenv load inside OUR guarded override.
            _GuardedDotEnvSettingsSource(
                settings_cls,
                env_file=".env",
                env_file_encoding="utf-8",
            ),
            file_secret_settings,
        )

    @model_validator(mode="after")
    def _autocompression_requires_strict_markers(self) -> Settings:
        """nhi-3 secure defaults — the compression-automation knob PAIR.

        ``hooks.auto_compress=true`` turns ``post_tool_call`` into a
        side-effecting CCR write whose receipt is a ``[compressed: ...]``
        marker the harness substitutes into its window. The A2 strict
        gate (``ccr.validate_markers``) is what makes such markers
        redeemable only after existence + integrity + issuer-provenance
        checks; enabling autocompression WITHOUT it mints
        loosely-redeemable cache rows (any caller holding the hash gets
        the content back with zero provenance resistance) and is refused
        at the config boundary. Both knobs are checked in the SAME
        ``Settings`` object — an automation deployment cannot split them
        across config files or env layers. Per-call ``auto_compress=true``
        stays a caller-controlled escape hatch (A2 register N3): this
        gate governs the deployment-level automation (the W3+ harness
        configs), not individual invocations.
        """
        if self.hooks.auto_compress and not self.ccr.validate_markers:
            raise ValueError(
                "hooks.auto_compress=true requires ccr.validate_markers=true "
                "in the same config — autocompression mints [compressed: ...] "
                "markers that must redeem only through the strict validation "
                "gate (existence + integrity + provenance); "
                "set ccr.validate_markers=true or disable hooks.auto_compress"
            )
        return self

    def resolve_paths(self) -> None:
        self.vesma.vault_path = self.vesma.vault_path.expanduser().resolve()
        self.vesma.data_dir = self.vesma.data_dir.expanduser().resolve()
        # Resolve log_file only if non-empty; an empty Path("") becomes "."
        # which means "stderr only" — leave it as an empty Path().
        log_str = str(self.logging.log_file).strip()
        if log_str and log_str != ".":
            self.logging.log_file = self.logging.log_file.expanduser().resolve()
        else:
            self.logging.log_file = Path()

    def apply_runtime_env(self) -> None:
        """Apply conservative thread caps unless explicitly overridden by user env."""
        threads = str(self.runtime.cpu_threads)
        defaults = {
            "OMP_NUM_THREADS": threads,
            "OPENBLAS_NUM_THREADS": threads,
            "MKL_NUM_THREADS": threads,
            "NUMEXPR_NUM_THREADS": threads,
            "VECLIB_MAXIMUM_THREADS": threads,
            "BLIS_NUM_THREADS": threads,
            "TOKENIZERS_PARALLELISM": "false",
        }
        for key, value in defaults.items():
            os.environ.setdefault(key, value)

    @property
    def db_path(self) -> Path:
        return self.vesma.data_dir / self.vesma.db_name

    def migrate_layout(self) -> list[str]:
        """Consolidate scattered paths inside the canonical ``~/.vesma/`` home.

        Detection rules (all idempotent — only moves if old exists AND new doesn't):

        * A database sitting at the ``~/.vesma`` root (``vesma.db`` — or the
          6.0.0-era default ``mnemos.db``) with siblings → moved to
          ``~/.vesma/data/``.
        * Old vault ``~/mnemos-vault/`` → moved to ``~/.vesma/vault/``.

        The LEGACY 5.x home ``~/.mnemos`` is deliberately NOT touched here —
        migrating it is the explicit ``vesma migrate-store`` mover's job
        (ADR-0044: the v2.1 auto-run precedent caused startup races, and the
        fork-refusal gate steers users to the mover instead).

        The config file ``~/.vesma/config.yaml`` stays in place — it lives at
        the home root, not under ``data/``.

        Returns a list of human-readable descriptions of what was moved
        (empty if nothing was migrated).
        """
        actions: list[str] = []
        home = Path.home()
        new_data = self.vesma.data_dir
        new_vault = self.vesma.vault_path

        # ── Data dir consolidation ────────────────────────────────────────
        # Flat layout: vesma.db (or the 6.0.0-era mnemos.db) directly under
        # the home root. Canonical: ~/.vesma/data/<db>.
        # Only consolidate if the *default* data_dir is in use (i.e. the user
        # hasn't overridden it to a custom path). If data_dir was overridden
        # via config/env, we respect that and skip migration.
        old_data_root = home / ".vesma"
        default_new_data = (home / ".vesma" / "data").resolve()
        root_db = next(
            (name for name in (LEGACY_DB_FILENAME, "vesma.db") if (old_data_root / name).exists()),
            None,
        )
        if (
            new_data == default_new_data
            and root_db is not None
            and not (new_data / root_db).exists()
        ):
            # Cascade fix 2026-10-09: 0700 on every created level.
            ensure_private_dir(new_data)
            for item in old_data_root.iterdir():
                # Don't move config.yaml, data/, vault/, logs/, cache/ — those
                # are either already in the right place or belong at root.
                if item.name in ("config.yaml", "data", "vault", "logs", "cache"):
                    continue
                dest = new_data / item.name
                if not dest.exists():
                    shutil.move(str(item), str(dest))
                    actions.append(f"data: {item.name} → {dest}")
                    logger.info("migrate_layout: moved %s → %s", item, dest)

        # ── Vault migration ───────────────────────────────────────────────
        # Old layout: ~/mnemos-vault/
        # New layout: ~/.vesma/vault/
        old_vault = home / "mnemos-vault"
        default_new_vault = (home / ".vesma" / "vault").resolve()
        if new_vault == default_new_vault and old_vault.is_dir() and not new_vault.exists():
            ensure_private_dir(new_vault.parent)
            shutil.move(str(old_vault), str(new_vault))
            actions.append(f"vault: {old_vault} → {new_vault}")
            logger.info("migrate_layout: moved vault %s → %s", old_vault, new_vault)

        return actions


def find_config_file(config_path: str | Path | None = None) -> Path | None:
    """Resolve the config file :func:`load_settings` would load, or ``None``.

    Zero-config support (ADR-0017 Phase 0, D6): a ``None`` return means no
    user config exists anywhere on the search path, so ``load_settings``
    falls back to the built-in safe defaults (loopback bind, storage under
    ``~/.vesma/``). Surfaces such as ``vesma serve`` use this to tell the
    zero-config profile apart from an explicit config.

    Search order (identical to :func:`load_settings`):
      1. Explicit config_path argument
      2. VESMA_CONFIG env var
      3. ./config.yaml in cwd
      4. ~/.vesma/config.yaml

    Env handling for ``vesma.data_dir`` / ``vesma.vault_path`` (per field,
    high → low; full contract in ``Settings.settings_customise_sources``):
      config-file value > canonical env (``VESMA_VESMA__DATA_DIR`` /
      ``VESMA_VESMA__VAULT_PATH``) > short alias (``VESMA_DATA_DIR`` /
      ``VESMA_VAULT__VAULT_PATH``, issue #139 compatibility) > ``.env`` file >
      defaults.
    """
    if config_path is None:
        env_config = os.environ.get("VESMA_CONFIG") or ""
        candidates: list[Path | None] = [
            Path(env_config) if env_config else None,
            Path.cwd() / "config.yaml",
            Path.home() / ".vesma" / "config.yaml",
        ]
    else:
        candidates = [Path(config_path)]

    for candidate in candidates:
        if candidate and _candidate_is_file(candidate):
            return candidate
    return None


def _candidate_is_file(candidate: Path) -> bool:
    """``is_file()`` that reads a permission-refused candidate as absent
    (card 4c8a0cbe, defect leg (b)): a non-traversable CWD makes the
    candidate ``stat`` raise ``PermissionError`` — the optional config
    search must degrade to "not found", never crash the settings load.
    Non-permission OS errors keep their class (loud)."""
    try:
        return candidate.is_file()
    except PermissionError:
        return False


# ── Legacy home detection + fork refusal (ADR-0044 gate 5) ────────────────────

#: The 5.x-era store home. NEVER written by the 6.x code — only read by the
#: detection helpers below and migrated only by the explicit
#: ``vesma migrate-store`` mover.
LEGACY_HOME_DIRNAME: str = ".mnemos"
#: The 6.x canonical store home (every default lives under it).
CANONICAL_HOME_DIRNAME: str = ".vesma"
#: The 6.0.0-era default database name (superseded by the home flip; still
#: recognized for consolidation inside ~/.vesma).
LEGACY_DB_FILENAME: str = "mnemos.db"

#: The one-line fix hint every legacy surface prints (fork refusal, legacy
#: config diagnostics, `vesma update` detection). Exact spelling is part of
#: the UX contract — tests pin it.
MIGRATE_HINT: str = "vesma migrate-store --from ~/.mnemos --to ~/.vesma --apply"


def legacy_home(home: Path | None = None) -> Path:
    """The 5.x-era store home (``~/.mnemos``) for the given (or real) home."""
    base = home if home is not None else Path.home()
    return base / LEGACY_HOME_DIRNAME


def canonical_home(home: Path | None = None) -> Path:
    """The 6.x canonical store home (``~/.vesma``) for the given (or real) home."""
    base = home if home is not None else Path.home()
    return base / CANONICAL_HOME_DIRNAME


def _store_db_names(home_dir: Path) -> list[Path]:
    """Memories-database candidates inside a store home (mover parity).

    Same four candidates :mod:`vesma.store_migration._resolve_layout`
    recognizes — a plain ``exists()`` check each, no sqlite open.
    """
    data = home_dir / "data"
    return [
        data / LEGACY_DB_FILENAME,
        home_dir / LEGACY_DB_FILENAME,
        data / "vesma.db",
        home_dir / "vesma.db",
    ]


def _dir_has_entries(path: Path) -> bool:
    """True when ``path`` is a directory holding at least one entry."""
    try:
        next(iter(path.iterdir()))
    except (OSError, StopIteration):
        return False
    return True


def legacy_home_is_substantial(home: Path | None = None) -> bool:
    """True when the legacy ``~/.mnemos`` home carries SUBSTANTIAL content.

    "Substantial" (ADR-0044 fork-refusal gate 5): a memories database (any
    name the mover recognizes), a non-empty ``data/``, a non-empty ``vault/``,
    or a ``config.yaml``. Logs-only / cache-only leftovers do NOT block — a
    stale directory must not hold the 6.x clean sheet hostage.
    """
    legacy = legacy_home(home)
    if not legacy.is_dir():
        return False
    if any(db.is_file() for db in _store_db_names(legacy)):
        return True
    if (legacy / "config.yaml").is_file():
        return True
    if _dir_has_entries(legacy / "data"):
        return True
    return _dir_has_entries(legacy / "vault")


def canonical_home_is_fresh(home: Path | None = None) -> bool:
    """True when the canonical ``~/.vesma`` home does not hold a store yet.

    Fresh = missing, or present with no memories database and no config.yaml
    (stray logs/cache siblings do not count as a store). A migrated or
    otherwise materialized home is NOT fresh — the fork gate must never
    refuse on it (the 2026-10-08 production shape: both homes exist, the
    canonical one is the mover's output).
    """
    target = canonical_home(home)
    if not target.is_dir():
        return True
    if any(db.is_file() for db in _store_db_names(target)):
        return False
    return not (target / "config.yaml").is_file()


class LegacyStoreForkRefused(ClickException):
    """Zero-config use of a fresh ``~/.vesma`` refused (ADR-0044 gate 5).

    Raised by :func:`load_settings` ONLY in the pure zero-config profile —
    no explicit ``config_path`` argument, no ``VESMA_CONFIG``, no
    ``./config.yaml`` — when a substantial legacy ``~/.mnemos`` home exists
    and the canonical ``~/.vesma`` is fresh. An explicit config anywhere is
    the operator's call and is never refused.

    Subclasses ``click.ClickException`` so EVERY CLI command surfaces the
    refusal as a one-line ``Error: …`` with exit code 1 instead of a raw
    traceback. ``code`` is the stable diagnostic token doctor prints.
    """

    code: str = "legacy-home"

    def __init__(self, legacy: Path, hint: str = MIGRATE_HINT) -> None:
        self.legacy = legacy
        self.hint = hint
        super().__init__(
            f"refusing to start on a fresh {canonical_home()} while a legacy "
            f"store exists at {legacy} (no silent store split, ADR-0044 "
            f"gate 5) — migrate first: {hint}"
        )


class LegacyConfigError(ClickException):
    """A legacy-era config file was loaded (section ``mnemos:`` or flat
    old-era keys that now live inside a section).

    Raised by :func:`load_settings` instead of the raw pydantic
    ``extra_forbidden`` error, with the migration hint attached. Key NAMES
    are reported; values are never printed (privacy contract).
    """

    code: str = "legacy-config"

    def __init__(self, detail: str, hint: str = MIGRATE_HINT) -> None:
        self.hint = hint
        super().__init__(
            f"legacy config detected ({detail}) — run `{hint}`; or move the "
            "keys into the canonical `vesma:`/section layout manually"
        )


def _legacy_section_field_names() -> frozenset[str]:
    """Field names of every Settings section model (the "old-era flat key"
    universe: a 5.x flat key was today's section field)."""
    names: set[str] = set()
    for field in Settings.model_fields.values():
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            names.update(annotation.model_fields)
    return frozenset(names)


def _legacy_config_error(exc: ValidationError) -> LegacyConfigError | None:
    """Map a pydantic ``extra_forbidden`` validation error onto the typed
    legacy-config error, or return ``None`` when nothing legacy is involved
    (a genuine typo stays a raw pydantic error — honest diagnostics)."""
    extras = [
        str(err["loc"][0])
        for err in exc.errors()
        if err.get("type") == "extra_forbidden" and len(err.get("loc", ())) == 1
    ]
    if not extras:
        return None
    known = _legacy_section_field_names()
    legacy_keys = sorted(key for key in extras if key in known)
    legacy_section = "mnemos" in extras
    parts: list[str] = []
    if legacy_section:
        parts.append("section `mnemos:`")
    if legacy_keys:
        parts.append("legacy top-level keys: " + ", ".join(legacy_keys))
    if not parts:
        return None
    return LegacyConfigError("; ".join(parts))


def _enforce_fork_refusal(
    *,
    explicit_config: str | Path | None,
    found: Path | None,
) -> None:
    """ADR-0044 gate 5 — refuse a fresh canonical home over a legacy store.

    Fires ONLY in the pure zero-config profile (nothing was passed and
    nothing was found anywhere on the search path). Any explicit config
    choice — argument, ``VESMA_CONFIG``, ``./config.yaml`` — is the
    operator's call and is honored as-is.
    """
    if explicit_config is not None or found is not None:
        return
    if os.environ.get("VESMA_CONFIG", "").strip():
        return
    if not legacy_home_is_substantial():
        return
    if not canonical_home_is_fresh():
        return
    raise LegacyStoreForkRefused(legacy_home())


def load_settings(config_path: str | Path | None = None) -> Settings:
    """Load settings from YAML config file with env var overrides.

    Search order:
      1. Explicit config_path argument
      2. VESMA_CONFIG env var
      3. ./config.yaml in cwd
      4. ~/.vesma/config.yaml

    When no config file is found (zero-config profile), the built-in
    defaults apply: loopback-only API bind (127.0.0.1:8787), storage
    auto-created under ``~/.vesma/``, FTS5 lexical recall active with or
    without an embedding provider (vector leg degrades non-fatally).
    See :func:`find_config_file` for programmatic detection.

    Legacy-era guards:

    * A config file carrying the 5.x ``mnemos:`` section or old-era flat
      keys (e.g. a top-level ``graph_walk``) raises :class:`LegacyConfigError`
      with the ``vesma migrate-store`` hint — never the raw pydantic
      ``extra_forbidden`` traceback.
    * The pure zero-config profile over a substantial legacy ``~/.mnemos``
      home raises :class:`LegacyStoreForkRefused` (ADR-0044 gate 5) instead
      of silently forking a fresh ``~/.vesma`` store.
    """
    found = find_config_file(config_path)
    config_data: dict[str, Any] = {}
    if found is not None:
        with found.open(encoding="utf-8") as fh:
            config_data = yaml.safe_load(fh) or {}

    try:
        settings = Settings(**config_data)
    except ValidationError as exc:
        legacy = _legacy_config_error(exc)
        if legacy is not None:
            raise legacy from exc
        raise
    _enforce_fork_refusal(explicit_config=config_path, found=found)
    settings.resolve_paths()
    settings.migrate_layout()
    settings.apply_runtime_env()
    _warn_federation_mtls_pinning_off(settings)
    return settings


#: Peers already warned about in THIS process (cli-audit 2026-10-08 P2:
#: ``load_settings`` runs more than once per CLI invocation — the command
#: body plus the console-script vitals recorder — and the same peer warning
#: used to print once per load). One warning per peer per process is the
#: contract; long-running surfaces (serve/mcp-server) also stop re-warning
#: on every config reload.
_MTLS_PINNING_WARNED: set[str] = set()


def _warn_federation_mtls_pinning_off(settings: Settings) -> None:
    """Warn when federation is active but a peer has mTLS pinning off.

    Federation is considered active when at least one peer is configured
    (``settings.federation.peers`` is non-empty — there is no separate
    ``enabled`` flag; a non-empty peers map is the activation signal).
    For each such peer whose ``mtls_cert_fingerprint`` is ``None``, emit
    a warning so the operator knows pinning is OFF (operator opt-out).
    This is non-breaking — a warning only, not a refusal. ADR-0016
    recommends pinning for networked deployments; the warning makes the
    opt-out visible at config-load time rather than silently accepted.

    Once per peer per process (cli-audit 2026-10-08 P2): repeated config
    loads inside one invocation must not repeat the warning.
    """
    fed = settings.federation
    if not fed.peers:
        return
    for peer_id, peer in fed.peers.items():
        if peer.mtls_cert_fingerprint is None and peer_id not in _MTLS_PINNING_WARNED:
            _MTLS_PINNING_WARNED.add(peer_id)
            logger.warning(
                "Peer '%s' has no mTLS cert fingerprint — pinning OFF "
                "(operator opt-out). Set mtls_cert_fingerprint to "
                "SHA-256 hex to enable pinning.",
                peer_id,
            )
