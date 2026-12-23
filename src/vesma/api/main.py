"""FastAPI HTTP API for Vesma.

Mirrors MCP tools as REST endpoints.
Loopback-bound by default (127.0.0.1) — do not expose externally without auth.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from fastapi import FastAPI, File, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import AliasChoices, BaseModel, Field, ValidationError
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.middleware.cors import CORSMiddleware

from vesma import __version__
from vesma.ambient import IDENTITY_MAX_CHARS, compose_ambient, surface_now
from vesma.api.auth import router as auth_router
from vesma.api.auth_store import AuthStore
from vesma.api.federation import router as federation_router
from vesma.api.mcp_endpoint import (
    MCP_HTTP_MOUNT_PATH,
    McpHttpEndpoint,
    McpTokenDeps,
    build_mcp_session_manager,
)
from vesma.api.middleware import (
    AuthMiddleware,
    DeprecationMiddleware,
    InstanceIdHeaderMiddleware,
    VitalsVerbMiddleware,
)
from vesma.api.rate_limit import limiter
from vesma.config import ApiConfig, Settings, load_settings
from vesma.context_rewrite import ContextRewriteRateLimitError
from vesma.hooks import HOOK_ACTIONS, dispatch_hook
from vesma.manager import MemoryManager, SessionAgentMismatchError
from vesma.mcp_namespace import TokenQuota
from vesma.models import (
    CHECKPOINT_FIELDS,
    AgentRecallQuery,
    FilterRequest,
    Memory,
    MemoryCreate,
    MemoryStatus,
    MemoryType,
    RuleIngestRequest,
    RuleRemoveRequest,
    SearchQuery,
    TagContractError,
    is_quarantined,
    normalize_tag_aliases,
    validate_tag_contract,
)
from vesma.session_ledger import (
    LedgerBackpressureError,
    LedgerCloseForbiddenError,
    LedgerDisabledError,
    LedgerRateLimitError,
)
from vesma.sessions import SessionStore
from vesma.sessions.api import router as sessions_router

logger = logging.getLogger(__name__)
_logger = logger  # backward-compat alias used by CORS/tags code paths
_manager: MemoryManager | None = None


def _setup_cors(application: FastAPI, settings: Settings) -> None:
    """Add CORSMiddleware when CORS is enabled and origins are configured.

    Strict default: if cors_enabled=False or cors_allow_origins is empty,
    no middleware is added and no cross-origin request is permitted.

    Security invariant: allow_origins=["*"] combined with
    allow_credentials=True is forbidden by the Fetch/CORS specification
    (a credential-bearing wildcard response is rejected by all compliant
    browsers and signals a misconfiguration).  This combination raises
    ValueError at startup rather than silently shipping a broken config.
    """
    cfg = settings.api
    if not cfg.cors_enabled or not cfg.cors_allow_origins:
        return
    if "*" in cfg.cors_allow_origins and cfg.cors_allow_credentials:
        raise ValueError(
            "CORS misconfiguration: cors_allow_origins=['*'] combined with "
            "cors_allow_credentials=True is forbidden by the CORS spec. "
            "Either restrict cors_allow_origins to explicit origins or set "
            "cors_allow_credentials=False."
        )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_allow_origins,
        allow_credentials=cfg.cors_allow_credentials,
        allow_methods=cfg.cors_allow_methods,
        allow_headers=cfg.cors_allow_headers,
    )
    _logger.info("CORS enabled for %d origin(s)", len(cfg.cors_allow_origins))


def get_manager(config: str | None = None) -> MemoryManager:
    """Return the process-wide :class:`MemoryManager` singleton.

    ``config`` is only consulted on the FIRST call (when the singleton
    is constructed); later calls return the cached instance and ignore
    it — same semantics as :func:`vesma.cli._manager.get_manager`.
    Added for the native mesh serve wiring (W2) so ``vesma serve
    --config …`` can seed the singleton MeshServer shares with the
    in-process HTTP app; callers that pass nothing keep the old
    config-discovery behaviour.
    """
    global _manager
    if _manager is None:
        _manager = MemoryManager(load_settings(config))
    return _manager


# ── Startup guard (ADR-0014 §Trust zones) ─────────────────────────────────────


def _is_loopback_host(host: str) -> bool:
    if host in {"localhost", "ip6-localhost"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_non_loopback_auth(api_cfg: ApiConfig) -> None:
    """Exit non-zero if a non-loopback bind is attempted without required auth config.

    Enforced at startup so a misconfigured ``auth_enabled: false`` server never
    becomes reachable from the network without credentials.
    """
    if _is_loopback_host(api_cfg.host):
        return

    missing: list[str] = []
    if not api_cfg.auth_enabled:
        missing.append("api.auth_enabled=true")
    if not api_cfg.totp_enabled:
        missing.append("api.totp_enabled=true")
    if not api_cfg.behind_tls_proxy:
        missing.append("api.behind_tls_proxy=true")

    if missing:
        print(
            f"FATAL: non-loopback bind ({api_cfg.host!r}) requires: "
            + ", ".join(missing)
            + ".  See docs/security.md for the remote setup guide.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    # TOTP enabled but master key missing → refuse to start
    if api_cfg.totp_enabled and not api_cfg.totp_master_key.get_secret_value():
        print(
            "FATAL: api.totp_enabled=true but VESMA_API__TOTP_MASTER_KEY is not set.",
            file=sys.stderr,
        )
        raise SystemExit(1)


#: W1 (ArchCom 2026-12-14 tools-audit contract): the audit actor of the
#: startup zone re-verify — there is no agent on this path (the PG7
#: binding is the tool layer's; the audit writer only demands a
#: non-empty named actor).
_SERVICE_STARTUP_ACTOR = "service-startup"


def _reverify_graph_zones(mgr: MemoryManager) -> None:
    """Read-only zone re-verify at service startup (W1, ArchCom
    2026-12-14): the GRANTED zones (the grant journal, read via
    :func:`acl_grant.granted_zone_roots`) are compared against the LIVE
    ACLs (:func:`acl_grant.zone_drift_rows` — read-only ``getfacl``,
    the expected plan computed in THIS process, no ownership gate).
    Every verified zone root is resolved to its registered project
    (realpath match against the registration's first path) and the
    verdict is stamped into THAT project's sidecar ``graph_meta``
    (:func:`code_graph_store.zone_drift_key`) — an ISO timestamp when
    the zone drifted, ``"0"`` when it re-verified clean — written ONCE
    per lifespan cycle, idempotently, so the next ``vesma doctor``
    (DR-27) surfaces a non-``"0"`` stamp as a WARN pointing at
    ``vesma graph grant <root>``. A granted root with no registered
    project is a log line only (nothing to stamp onto); a clean
    re-verify OVERWRITES the stamp with ``"0"`` (the operator's
    re-grant plus a restart closes the finding).

    HARD contract rules: not a single ``setfacl`` call from the service
    (the files are the operator's — the service can only ask for a
    re-grant); exceptions NEVER break startup — ``GrantError``/OSError
    on any zone logs and moves to the next zone, the whole loop is
    guarded; a failed ``getfacl`` probe ("unknown") is NO evidence and
    is never reported as drift (honest zero: unavailable ≠ drifted).
    A disabled ``code_graph`` flag (default) is a silent no-op."""
    from vesma.codegraph import acl_grant
    from vesma.codegraph.service import get_graph_service
    from vesma.storage.code_graph_store import zone_drift_key

    if not mgr.settings.code_graph.enabled:
        return
    try:
        uid = acl_grant.resolve_service_uid()
        zones = acl_grant.granted_zone_roots()
        if not zones:
            return
        service = get_graph_service(mgr)
        # One registry read; zone roots resolve to projects on the
        # REALPATH (the journal stores realpathed keys, the registry
        # stores the operator's spelling — the spellings may drift).
        registered: dict[str, str] = {}
        for project in mgr.sqlite.list_projects():
            paths = [p for p in (project.paths or []) if isinstance(p, str) and p.strip()]
            if paths and os.path.isabs(paths[0]):
                # The FIRST registered path is the index root (PG2).
                registered[os.path.realpath(paths[0])] = project.name
        verdicts: dict[str, bool] = {}  # project name → drifted?
        for root in zones:
            try:
                rows = acl_grant.zone_drift_rows(root, uid)
            except (acl_grant.GrantError, OSError) as exc:
                # Missing/unverifiable root — ghosthood and unreadability
                # are reported by the list/status surfaces, not here.
                logger.warning(
                    "codegraph: zone re-verify skipped root %s: %s",
                    os.path.basename(root) or root,
                    exc,
                )
                continue
            # A failed getfacl probe is NO evidence — "unknown" is never
            # reported as drift (honest zero: unavailable ≠ drifted).
            bad = [
                r for r in rows if r["state"] != "granted" and not r["state"].startswith("unknown")
            ]
            name = registered.get(os.path.realpath(root))
            if name is None:
                if bad:
                    logger.warning(
                        "codegraph: zone drift for UNREGISTERED root %s: %s — "
                        "re-run `vesma graph grant <zone>`",
                        os.path.basename(root) or root,
                        "; ".join(
                            f"{os.path.basename(r['path']) or r['path']}: {r['state']}" for r in bad
                        ),
                    )
                continue
            verdicts[name] = bool(bad)
            if not bad:
                continue
            logger.warning(
                "codegraph: zone drift for project %s (root %s): %s — "
                "re-run `vesma graph grant <zone>`",
                name,
                os.path.basename(root) or root,
                "; ".join(f"{os.path.basename(r['path']) or r['path']}: {r['state']}" for r in bad),
            )
            service.audit.record(
                name,
                "graph-read",
                _SERVICE_STARTUP_ACTOR,
                reason="zone-drift",
                details={
                    # Basenames only: the audit trail leaves the process.
                    "root": os.path.basename(root) or root,
                    "entries": [
                        {
                            "path": os.path.basename(r["path"]) or r["path"],
                            "spec": r["spec"],
                            "state": r["state"],
                        }
                        for r in bad
                    ],
                },
            )
        for name, drifted in verdicts.items():
            # ONE stamp per project per lifespan cycle (idempotent).
            service.store.set_meta(
                zone_drift_key(name),
                datetime.now(UTC).isoformat() if drifted else "0",
            )
    except Exception as exc:  # never break startup on a diagnostics leg
        logger.warning("codegraph: zone re-verify failed (startup continues): %s", exc)


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    mgr = get_manager()  # warm up (also runs the DDL on the shared db file)
    settings = mgr.settings

    # T-AUTH: startup guard — must run before any state is exposed.
    _check_non_loopback_auth(settings.api)

    # Expose API config on app.state so AuthMiddleware can read it without
    # calling load_settings() on every request.
    application.state.api_config = settings.api

    # ADR-0049 Lock 3 (wave 1): the instance identity for the
    # X-Vesma-Instance-Id response header — the SAME ensured identity the
    # hello frame and instances.json carry (read-only here: the serve/run
    # startup already minted it; direct app boots resolve without minting).
    from vesma.service.instance import current_instance_id

    application.state.instance_id = current_instance_id(settings.vesma.data_dir)

    # M16: own SessionStore lives on app.state so the A2A router can
    # pick it up.  Re-uses the same db_path as MemoryManager so the
    # schema and WAL are shared.
    store = SessionStore(settings.db_path)
    application.state.sessions_store = store

    # T-AUTH: AuthStore on app.state for auth router and middleware.
    auth_store = AuthStore(settings.db_path)
    application.state.auth_store = auth_store

    # Start the background processor so raw memories added via the HTTP
    # API are automatically clustered → synthesized → quality-gated →
    # published + vector-indexed. Without this, POST /memories leaves
    # memories in `raw` status forever (queue grows, last_processed_at
    # stays None) — the same bug previously fixed for the MCP server
    # (see CHANGELOG [2.3.0] "Background processor not running").
    mgr.start_background_processor()

    # Start the background secrets scanner (Layer 2 defence-in-depth,
    # #89). No-op when ``scanner.enabled`` is False. Runs on its own
    # daemon thread so it never blocks the HTTP request loop.
    from vesma.scanner_runtime import get_scanner

    scanner = get_scanner(mgr)
    scanner.start()

    # W1 (ArchCom 2026-12-14): read-only re-verify of every registered
    # graph zone against the live ACLs — once per lifespan cycle, BEFORE
    # the app serves. Never raises (all-guarded), never mutates ACLs; a
    # drifted zone is logged loudly and stamped for `vesma doctor`.
    _reverify_graph_zones(mgr)

    # S2 phase 2 — background federation metadata poller (ADR-0021
    # Q10.2 poll-first, default-off). asyncio task on the serve loop:
    # the poller spends its life awaiting the mesh CLI subprocess, so
    # it must not occupy a thread. No-op when ``meta_poll.enabled`` is
    # False — without the config key the lifespan is byte-identical to
    # phase 1.
    meta_poller = None
    if settings.federation.meta_poll.enabled:
        from vesma.meta_poller import MetaPoller

        meta_poller = MetaPoller(mgr.sqlite, settings.federation)
        meta_poller.start()

    # ADR-0050 W1 — the in-core MCP streamable HTTP plane mounted at
    # ``/mcp`` (see the ``app.mount`` below). The gate + token deps are
    # published on app.state so the mounted gate resolves them per
    # request; a bare app without a lifespan cycle leaves the flag unset
    # and the gate answers 404 (fail closed). The SDK session manager is
    # built lazily through vesma.mcp_server (ADR-0023: the mcp SDK is
    # imported only there — core/API imports never load it). Token deps
    # are first-use lazy too: no /mcp traffic = no token registry, no
    # signing-key mint.
    application.state.mcp_endpoint_enabled = settings.mcp.endpoint_enabled
    application.state.mcp_token_deps = McpTokenDeps(settings)
    # ADR-0050 W3 — the per-token quota (the resource axis of harness
    # isolation): a sliding in-process window keyed by the token jti,
    # checked by the gate before every session-manager hand-off. The
    # object is process-local by design (F1: one core process).
    application.state.mcp_token_quota = TokenQuota(settings.mcp.quota.calls_per_minute)
    mcp_session_manager: Any = None
    if settings.mcp.endpoint_enabled:
        try:
            mcp_session_manager = build_mcp_session_manager()
        except ImportError as exc:
            # The SDK is a base dependency (ADR-0023), so this is a broken
            # install — but the API plane must keep serving (the stdio MCP
            # leg was never in-process here): fail closed on THIS surface
            # only (the mounted gate answers 503 without a manager) and let
            # the doctor transport check carry the loud remediation.
            logger.warning(
                "MCP HTTP endpoint unavailable this boot: mcp SDK import failed (%s) — "
                "`vesma doctor` reports the transport check; reinstall the mcp SDK",
                exc,
            )
        else:
            application.state.mcp_session_manager = mcp_session_manager
    #: run() is once-per-instance, so the context is entered per lifespan
    #: cycle around the SAME yield the other background legs use; a
    #: disabled/unavailable endpoint keeps the app byte-identical to a
    #: no-op (the nullcontext placeholder keeps one code path below).
    mcp_session_cm: AbstractAsyncContextManager[None] = nullcontext()
    if mcp_session_manager is not None:
        mcp_session_cm = mcp_session_manager.run()

    try:
        async with mcp_session_cm:
            yield
    finally:
        if meta_poller is not None:
            await meta_poller.stop()
        scanner.stop()
        mgr.stop_background_processor()
        store.close()
        auth_store.close()
        application.state.mcp_token_deps.close()
        if _manager is not None:
            _manager.close()
        # Null the singleton WITH the close: get_manager() must never hand
        # out a CLOSED manager to a later user (uvicorn in-process shutdown
        # → a next lifespan cycle, incl. ServiceApp's shared mesh helper,
        # issue #510). Same semantics as cli._manager.reset_manager().
        globals()["_manager"] = None


app = FastAPI(
    title="Vesma",
    description="Standalone memory & knowledge server for AI agents.",
    version=__version__,
    lifespan=lifespan,
    # Bind only to loopback by default; controlled by uvicorn host arg
    docs_url="/docs",
    redoc_url="/redoc",
)

# T-AUTH: rate limiter state + exception handler
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]


def _tag_contract_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    """A refused tag set answers 422 with the contract message, never a 500.

    6.0.0 input alias: the ``vesma:*`` alias normalizes at every input
    boundary, and an UNKNOWN alias subtype (or any other contract
    violation) must refuse LOUDLY but cleanly — the same caller-facing
    discipline as the #407 task-boundary 400s: the contract error string
    reaches the client, a raw traceback does not. (Registered for
    TagContractError only; the annotation is the Starlette handler
    protocol's Exception, which mypy --strict requires.)
    """
    return JSONResponse(status_code=422, content={"detail": str(exc)})


app.add_exception_handler(TagContractError, _tag_contract_error_handler)

# T-AUTH: auth middleware (runs after CORS, before routes)
app.add_middleware(AuthMiddleware)
# ADR-0026 phase A2 — REST verb boundary (innermost, route-template only).
app.add_middleware(VitalsVerbMiddleware)
# REST deprecation aliases (card vesma-rest-deprecation-middleware): root
# API paths get Deprecation/Link headers pointing at /api/v1/* until 6.0
# moves the routes physically. Orthogonal to the AuthMiddleware/VitalsVerb
# bypass lists — no auth or vitals semantics change here.
app.add_middleware(DeprecationMiddleware)
# ADR-0049 wave 1 — every response names its instance (X-Vesma-Instance-Id;
# additive observability: a bare test app without app.state.instance_id
# serves unstamped, never fails).
app.add_middleware(InstanceIdHeaderMiddleware)

# ADR-0050 W1 — the MCP streamable HTTP plane at /mcp. Mounted as raw
# ASGI behind the McpHttpEndpoint auth gate (Bearer agent token on every
# request, fail-closed — loopback trust of the REST API does NOT extend
# here; AuthMiddleware bypasses the path and the gate is the only auth).
# Per-request state (enabled flag, session manager, token deps) is
# resolved from app.state, which the lifespan populates — a bare app
# serves 404 from the gate.
app.mount(MCP_HTTP_MOUNT_PATH, McpHttpEndpoint())


# ── Health ─────────────────────────────────────────────────────────────────────


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe — process upness, nothing else.

    Always unauthenticated (AuthMiddleware bypass list): supervisors
    and load balancers poll it without a session. Never deprecated and
    never relocated — ``/health`` stays at the root by design.

    Answers ``{"status": "ok"}`` with HTTP 200 whenever the process is
    serving.
    """
    return {"status": "ok"}


# ── Dashboard / metrics (vesma-eyes, Vesma dashboard) ─────────────────────────────────────────


@app.get("/api/v1/stats")
async def dashboard_stats() -> dict[str, Any]:
    """Structured JSON dashboard data for vesma-eyes (Vesma dashboard)."""
    return get_manager().dashboard_stats()


@app.get("/api/v1/stats/timeseries")
async def stats_timeseries(
    metric: str = Query(default="memories_added"),
    range: str = Query(default="30d"),
    granularity: str = Query(default="day"),
) -> dict[str, Any]:
    """Temporal data for dashboard charts."""
    mgr = get_manager()
    # Parse range like "30d", "7d", "90d"
    days: int | None = None
    if range.endswith("d"):
        try:
            days = int(range[:-1])
        except ValueError:
            days = None
    elif range.endswith("h"):
        # Hour ranges not yet supported by the daily query; clamp to 1 day.
        days = 1
    if days is None or days <= 0:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid range '{range}'. Expected format like '30d' (positive integer + 'd').",
        )
    return mgr.timeseries(metric=metric, days=days, granularity=granularity)


def _prometheus_text(mgr: MemoryManager) -> str:
    """Render dashboard stats as Prometheus exposition text."""
    data = mgr.dashboard_stats()
    vol = data["volume"]
    filt = data["filter"]
    pipe = data["pipeline"]
    search = data["search"]
    vectors = data["vectors"]
    sessions = data["sessions"]
    lines: list[str] = []
    lines.append("# HELP vesma_memories_total Total number of memories in storage")
    lines.append("# TYPE vesma_memories_total gauge")
    lines.append(f"vesma_memories_total {vol['memories_total']}")
    lines.append("# HELP vesma_memories_by_status Memories by status")
    lines.append("# TYPE vesma_memories_by_status gauge")
    for s, c in vol["by_status"].items():
        lines.append(f'vesma_memories_by_status{{status="{s}"}} {c}')
    lines.append("# HELP vesma_memories_by_project Memories by project")
    lines.append("# TYPE vesma_memories_by_project gauge")
    for p, c in vol["by_project"].items():
        lines.append(f'vesma_memories_by_project{{project="{p}"}} {c}')
    lines.append("# HELP vesma_memories_by_agent Memories by agent")
    lines.append("# TYPE vesma_memories_by_agent gauge")
    for a, c in vol["by_agent"].items():
        lines.append(f'vesma_memories_by_agent{{agent="{a}"}} {c}')
    lines.append("# HELP vesma_memories_by_type Memories by memory_type")
    lines.append("# TYPE vesma_memories_by_type gauge")
    for t, c in vol["by_type"].items():
        lines.append(f'vesma_memories_by_type{{type="{t}"}} {c}')
    lines.append("# HELP vesma_filter_avg_reduction_pct Average filter reduction percentage")
    lines.append("# TYPE vesma_filter_avg_reduction_pct gauge")
    lines.append(f"vesma_filter_avg_reduction_pct {filt['avg_reduction_pct']}")
    lines.append("# HELP vesma_filter_filtered_total Memories with clean_content populated")
    lines.append("# TYPE vesma_filter_filtered_total gauge")
    lines.append(f"vesma_filter_filtered_total {filt['filtered_total']}")
    lines.append("# HELP vesma_pipeline_processed_total Total processed memories")
    lines.append("# TYPE vesma_pipeline_processed_total counter")
    lines.append(f"vesma_pipeline_processed_total {pipe['processed_total']}")
    lines.append("# HELP vesma_pipeline_dlq_depth Current DLQ depth")
    lines.append("# TYPE vesma_pipeline_dlq_depth gauge")
    lines.append(f"vesma_pipeline_dlq_depth {pipe['dlq_depth']}")
    lines.append("# HELP vesma_search_requests_total Total search requests since restart")
    lines.append("# TYPE vesma_search_requests_total counter")
    lines.append(f"vesma_search_requests_total {search['requests_total']}")
    lines.append(
        "# HELP vesma_search_cross_project_requests_total "
        "Search requests in the explicit global (cross-project) mode since restart"
    )
    lines.append("# TYPE vesma_search_cross_project_requests_total counter")
    lines.append(
        f"vesma_search_cross_project_requests_total {search['cross_project_requests_total']}"
    )
    lines.append("# HELP vesma_search_avg_latency_ms Average search latency in ms")
    lines.append("# TYPE vesma_search_avg_latency_ms gauge")
    lines.append(f"vesma_search_avg_latency_ms {search['avg_latency_ms']}")
    lines.append(
        "# HELP vesma_search_graph_supersedes_enriched_requests_total "
        "Search requests whose page the unconditional supersedes leg enriched since restart"
    )
    lines.append("# TYPE vesma_search_graph_supersedes_enriched_requests_total counter")
    lines.append(
        "vesma_search_graph_supersedes_enriched_requests_total "
        f"{search['graph_supersedes_enriched_requests_total']}"
    )
    lines.append(
        "# HELP vesma_search_graph_walk_enriched_requests_total "
        "Search requests whose page the flag-gated relates_to walk enriched since restart"
    )
    lines.append("# TYPE vesma_search_graph_walk_enriched_requests_total counter")
    lines.append(
        "vesma_search_graph_walk_enriched_requests_total "
        f"{search['graph_walk_enriched_requests_total']}"
    )
    # ADR-0030 A0 (issue #322) — relates_to auto-minting rate telemetry
    # (in-memory counters, since restart; '' buckets unscoped writes).
    graph = data["graph"]
    lines.append(
        "# HELP vesma_graph_auto_dedupe_edges_total "
        "relates_to edges minted by the auto-dedupe rule since restart"
    )
    lines.append("# TYPE vesma_graph_auto_dedupe_edges_total counter")
    lines.append(f"vesma_graph_auto_dedupe_edges_total {graph['auto_dedupe_edges_total']}")
    lines.append(
        "# HELP vesma_graph_auto_dedupe_edges_by_project "
        "Auto-minted relates_to edges by project since restart"
    )
    lines.append("# TYPE vesma_graph_auto_dedupe_edges_by_project counter")
    for p, c in graph["auto_dedupe_edges_by_project"].items():
        lines.append(f'vesma_graph_auto_dedupe_edges_by_project{{project="{p}"}} {c}')
    lines.append("# HELP vesma_vectors_indexed_total Indexed vectors")
    lines.append("# TYPE vesma_vectors_indexed_total gauge")
    lines.append(f"vesma_vectors_indexed_total {vectors['indexed_total']}")
    lines.append("# HELP vesma_sessions_active Active sessions (updated within 24h)")
    lines.append("# TYPE vesma_sessions_active gauge")
    lines.append(f"vesma_sessions_active {sessions['active']}")
    lines.append("# HELP vesma_sessions_total Total sessions")
    lines.append("# TYPE vesma_sessions_total gauge")
    lines.append(f"vesma_sessions_total {sessions['total']}")
    return "\n".join(lines) + "\n"


@app.get("/api/v1/metrics")
async def prometheus_metrics() -> Response:
    """Prometheus text exposition format for Grafana/observability."""
    mgr = get_manager()
    text = _prometheus_text(mgr) + mgr.vitals_exposition()
    return Response(
        content=text,
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@app.get("/metrics")
async def metrics() -> dict[str, Any]:
    """Legacy metrics endpoint — returns stats() JSON for backward compat.

    For Prometheus text format, use ``GET /api/v1/metrics``.
    """
    return get_manager().stats()


# ── Memories CRUD ──────────────────────────────────────────────────────────────


@app.post("/memories", response_model=Memory, status_code=201)
async def create_memory(data: MemoryCreate) -> Memory:
    """Create a memory — a thin wrapper over ``MemoryManager.add``.

    The body is a ``MemoryCreate`` (``content`` required); ``tags`` must
    satisfy the M2 tag contract (``project:<slug>``, ``agent:<slug>``
    and a ``vesma:<subtype>`` scope — validated per the
    ``strict_tag_contract`` setting). ``project`` / ``agent`` are derived
    from the tags and stored as denormalised columns for fast filtering.

    Returns the full ``Memory`` with HTTP 201. A malformed body (unknown
    enum value, ADR-0027 doc-grouping triple violation) is rejected with
    422 by the request-validation layer; a tag-contract violation (a
    missing required scope) maps to 422 with the SAME error string —
    the in-file fix pattern (#422/#432 defect class: the contract
    ``ValueError`` must not leak as a raw 500).
    """
    mgr = get_manager()
    settings = mgr.settings

    try:
        tags = validate_tag_contract(data.tags, strict=settings.vesma.strict_tag_contract)
    except ValueError as exc:
        # ``TagContractError`` (a ``ValueError``) is a client error, not a
        # server fault — same mapping discipline as ``_tags_call`` below.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    data.tags = tags
    project = next((t[len("project:") :] for t in tags if t.startswith("project:")), "")
    agent = next((t[len("agent:") :] for t in tags if t.startswith("agent:")), "")
    return mgr.add(data, project=project, agent=agent)


def _operator_context(request: Request | None) -> bool:
    """ADR-0019 §5 B2b amendment — is this request an OPERATOR context?

    ``quarantine_reason`` on the direct-access response is operator-only
    data (the retraction render itself is cause-neutral — CWE-209). The
    trust decision follows the T-AUTH conventions (ADR-0014):

    * ``api.auth_enabled=False`` (default) — the loopback single-operator
      deploy: the caller IS the operator, the field stays visible;
    * ``auth_enabled=True`` — only a request the AuthMiddleware admitted
      (``request.state.auth_session`` / ``auth_token`` set) is operator
      context; anything else loses the field (not the response).
    """
    if request is None:
        # No injected request ⇒ no admitted session ⇒ not operator context.
        # (Defensive: FastAPI injects the request in every real call path.)
        return False
    api_cfg = getattr(request.app.state, "api_config", None)
    if api_cfg is None or not getattr(api_cfg, "auth_enabled", False):
        return True
    state = getattr(request, "state", None)
    return (
        getattr(state, "auth_session", None) is not None
        or getattr(state, "auth_token", None) is not None
    )


@app.get("/memories/{memory_id}", response_model=Memory)
async def get_memory(memory_id: str, request: Request, include_raw: bool = False) -> Memory:
    """Read one memory by id (direct access).

    ADR-0019 §5 B2b: a quarantined row answers with the cause-neutral
    retraction render (see ``MemoryManager.get``); ``raw_content`` /
    ``clean_content`` / ``title`` are withheld on this channel. The
    ``quarantine_reason`` metadata field is visible only in an operator
    context (``_operator_context``) — the agent-facing response shape
    carries the retraction without the detector class.
    """
    mgr = get_manager()
    memory = mgr.get(memory_id)
    if memory is None:
        raise HTTPException(status_code=404, detail=f"Memory {memory_id} not found")
    if is_quarantined(memory) and not _operator_context(request):
        memory = memory.model_copy(update={"quarantine_reason": None})
    if not include_raw:
        memory = memory.model_copy(update={"raw_content": None})
    return memory


@app.get("/memories", response_model=list[Memory])
async def list_memories(
    status: str | None = None,
    project: str | None = None,
    agent: str | None = None,
    tags: str | None = None,
    task: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = Query(default=20, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[Memory]:
    """List recent memories, newest first (``GET /memories``).

    Filters AND together: ``status`` (a ``MemoryStatus`` value),
    ``project`` / ``agent`` slugs, ``tags`` (comma-separated, exact
    membership), ``task`` (ADR-0027 Phase 2 task scope — a bare slug,
    byte-identical to appending ``task:<slug>`` to ``tags``) and
    ``since`` / ``until`` ISO-8601 bounds on ``created_at``. Paging via
    ``limit`` (cap 500) / ``offset``. Quarantined rows never appear in
    listings (ADR-0019 §5), so a page may under-fill.

    Errors: 422 for an unknown ``status`` value (the valid set is
    echoed in the detail), 400 for an unsalvageable ``task`` slug —
    the manager boundary's ``ValueError`` string passes through
    unmodified (the #407 twin discipline).
    """
    mgr = get_manager()
    status_enum: MemoryStatus | None = None
    if status:
        try:
            status_enum = MemoryStatus(status)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid status '{status}'. Valid: {[s.value for s in MemoryStatus]}",
            ) from exc
    tag_list: list[str] | None = None
    if tags:
        # Input boundary (6.0.0): normalize vesma:* aliases so a typed
        # alias filters against the stored mnemos:* tags.
        tag_list = normalize_tag_aliases([t.strip() for t in tags.split(",") if t.strip()])
    # F2 (epic #308): the task boundary's ValueError (unsalvageable
    # slug / prefix-carrying value) maps to 400 like the recall twin —
    # the #407 twin discipline: the SAME error string, never a raw
    # traceback to the REST caller.
    try:
        return mgr.list_recent(
            limit=limit,
            offset=offset,
            project=project,
            agent=agent,
            task=task,
            status=status_enum,
            tags=tag_list,
            since=since,
            until=until,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ── Workflow lifecycle — nested under /memories/{id}/workflow (#96) ────────────
#
# Thin wrappers over MemoryManager.workflow_set / workflow_get /
# workflow_history. The state machine + 5 guardrails are enforced
# server-side in the manager — these endpoints MUST NOT re-validate, so
# there is exactly one enforcement path (the manager) that neither the
# MCP tool nor the REST layer can bypass.


class WorkflowSetRequest(BaseModel):
    """Body for ``POST /memories/{memory_id}/workflow``."""

    to: str
    actor: str
    reason: str = ""
    force: bool = False


@app.get("/memories/{memory_id}/workflow")
async def get_workflow(memory_id: str) -> dict[str, Any]:
    """Return the current workflow status + lock owner for a memory.

    ``workflow_status`` is normalised to ``open`` when the memory has
    never had its workflow set. Returns 404 when the memory does not exist.
    """
    mgr = get_manager()
    result = mgr.workflow_get(memory_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Memory {memory_id} not found")
    return result


@app.post("/memories/{memory_id}/workflow")
async def set_workflow(memory_id: str, req: WorkflowSetRequest) -> dict[str, Any]:
    """Transition a memory's workflow status through the state machine.

    Maps to ``workflow_set``. ``ValueError`` from the manager is a
    guardrail / state-machine violation → HTTP 409 (conflict). The manager
    is the single source of truth; no validation is duplicated here.
    """
    mgr = get_manager()
    try:
        return mgr.workflow_set(
            memory_id,
            req.to,
            actor=req.actor,
            reason=req.reason,
            force=req.force,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.delete("/memories/{memory_id}/workflow")
async def withdraw_workflow(
    memory_id: str,
    actor: str = Query(default="", description="Actor withdrawing the memory (free-form)."),
    reason: str = Query(default="DELETE withdraw", description="Reason for the withdrawal."),
    force: bool = Query(default=False, description="Override a lock held by another actor."),
) -> dict[str, Any]:
    """Cancel a memory's workflow by transitioning to the ``withdrawn`` state.

    ``DELETE`` is a **cancel / withdraw**, NOT a lock-release-to-resumable.
    It ends the workflow in ``withdrawn`` — a **terminal, irreversible**
    state from which no further transition is possible. The lock
    (``locked_by`` / ``locked_at``) is cleared as a side effect of reaching
    a terminal state, but the memory is NOT returned to a resumable
    ``open`` state. The state machine has no edge back to ``open`` from an
    active state, so this is the only cancellation path.

    Semantics:

    - To **finish** work normally, use ``POST .../workflow`` with
      ``to=done`` — that is the completion path.
    - ``DELETE`` is the **cancel / abandon** path: the workflow ends in
      ``withdrawn`` (terminal) and any held lock is released. Once
      withdrawn the memory cannot transition further.
    - ``force`` defaults to ``False``: the actor holding the lock can
      withdraw it without force. To override a lock held by a *different*
      actor, pass ``force=true`` (guardrail 4 — a reason is recorded).

    ``actor`` is required. A 409 is returned if the transition is
    forbidden (e.g. the memory is already terminal) or the lock is held
    by another actor without ``force``.
    """
    mgr = get_manager()
    if not actor:
        raise HTTPException(
            status_code=422,
            detail="actor query param is required to withdraw a memory's workflow",
        )
    try:
        return mgr.workflow_set(
            memory_id,
            "withdrawn",
            actor=actor,
            reason=reason,
            force=force,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class DeleteMemoryRequest(BaseModel):
    """Body for ``DELETE /memories/{memory_id}`` (Stage 1 tombstone)."""

    actor: str
    reason: str = ""


@app.delete("/memories/{memory_id}")
async def delete_memory(
    memory_id: str, request: Request, req: DeleteMemoryRequest | None = None
) -> dict[str, Any]:
    """Tombstone a memory (Stage 1 soft delete, ArchCom 2026-10-18).

    This is NOT the workflow-withdraw cancel (``DELETE .../workflow``) —
    it is the **delete** surface: ``workflow_status`` → ``tombstoned``
    (terminal), one hash-chained deletion-journal entry, lineage-broken
    quarantine for derived_from children, embed removal, cache
    invalidation. The row itself stays until Stage 2 (hard purge); there
    is no undelete in Stage 1.

    Owner-only (T-AUTH conventions, ADR-0014): with ``auth_enabled=true``
    the request must carry an admitted session/token — agent-facing MCP
    tokens get NO delete surface at all (the MCP tool registry has no
    delete tool; the generic workflow transition refuses ``tombstoned``).
    Loopback single-operator deploys (auth disabled) are owner context by
    definition. A non-operator caller gets **403**, a missing memory
    **404**, a state-machine/guardrail violation **409**.
    """
    if not _operator_context(request):
        raise HTTPException(
            status_code=403,
            detail="delete is owner-only: an authenticated operator session/token "
            "is required to tombstone a memory",
        )
    body = req or DeleteMemoryRequest(actor="")
    if not body.actor.strip():
        raise HTTPException(
            status_code=422, detail="actor is required (owner identity recorded in the journal)"
        )
    mgr = get_manager()
    try:
        return mgr.delete_memory(memory_id, actor=body.actor, reason=body.reason)
    except ValueError as exc:
        # Unknown memory (404) vs guardrail/state-machine/journal (409):
        # the manager's not-found message is stable ("not found'"), match
        # on it so clients can distinguish the two classes.
        if "not found" in str(exc):
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# ── Search ─────────────────────────────────────────────────────────────────────


@app.post("/search")
async def search(query: SearchQuery) -> list[dict[str, Any]]:
    mgr = get_manager()
    # F2 (epic #308): the task boundary's ValueError (unsalvageable slug /
    # prefix-carrying value) maps to 400 like the recall/save twins — the
    # #407 twin discipline: the SAME error string, never a raw traceback.
    try:
        results = mgr.search(
            query=query.query,
            # Input boundary (6.0.0): vesma:* aliases normalize to the
            # stored mnemos:* form before the exact-match tag filter.
            tags=normalize_tag_aliases(query.tags) if query.tags else query.tags,
            project=query.project,
            task=query.task,
            status=query.status,
            limit=query.limit,
            include_raw=query.include_raw,
            refined_only=query.refined_only,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    out = []
    for r in results:
        mem = r.memory
        content = mem.effective_content()
        if query.include_raw and mem.raw_content:
            content = mem.raw_content
        # ADR-0018 P1-b (M1 + review F1/F3): scan-at-issuance — BOTH echoed
        # strings (the exact content being issued, post raw_content swap,
        # and the title) are scanned/redacted per item; refuse mode drops
        # the item (fail-closed; drop log carries the memory id).
        scan = mgr.scan_issuance_item(
            content, title=mem.auto_title(), context=f"api:/search:{mem.id}"
        )
        if scan.refused:
            continue
        item = {
            "id": mem.id,
            "title": scan.title,
            "content": scan.content,
            "tags": mem.tags,
            "status": mem.status.value,
            "score": r.score,
            "search_type": r.search_type,
            "redactions": scan.redactions,
        }
        if scan.redactions:
            item["redacted_patterns"] = scan.redacted_patterns
        out.append(item)
    return out


# ── Per-agent recall (M3) ──────────────────────────────────────────────────────


@app.get("/recall/agent/{name}")
async def agent_recall(
    name: str,
    project: str | None = None,
    q: str | None = None,
    task: str | None = None,
    limit: int = Query(default=20, le=100),
) -> list[dict[str, Any]]:
    mgr = get_manager()
    # F2 review fix 1 (P1): the task boundary's ValueError (unsalvageable
    # slug / prefix-carrying value) maps to 400 like every other REST
    # twin of this wave — the #407 twin discipline; without the handler
    # the probe GET /recall/agent/x?task=my/task surfaced as a 500,
    # contradicting the documented 400.
    try:
        query = AgentRecallQuery(agent=name, project=project, query=q, task=task, limit=limit)
        results = mgr.agent_recall(query)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # ADR-0018 P1-b (M1 + review F1/F3): scan-at-issuance on BOTH echoed
    # strings (content and title) — same policy and per-item notes as
    # /search.
    out = []
    for r in results:
        scan = mgr.scan_issuance_item(
            r.memory.effective_content(),
            title=r.memory.auto_title(),
            context=f"api:/recall/agent:{r.memory.id}",
        )
        if scan.refused:
            continue
        item = {
            "id": r.memory.id,
            "title": scan.title,
            "content": scan.content,
            "tags": r.memory.tags,
            "created_at": r.memory.created_at.isoformat(),
            "redactions": scan.redactions,
        }
        if scan.redactions:
            item["redacted_patterns"] = scan.redacted_patterns
        out.append(item)
    return out


# ── Pipeline endpoints (M4) ────────────────────────────────────────────────────


@app.post("/process")
async def trigger_process(
    project: str | None = None,
    agent: str | None = None,
    limit: int = Query(default=100, le=500),
) -> dict[str, Any]:
    """Trigger end-to-end pipeline: cluster → synthesize → quality_gate → publish."""
    mgr = get_manager()
    summary = mgr.run_pipeline(project=project, agent=agent, limit=limit)
    return {"status": "ok", **summary}


@app.post("/reindex")
async def reindex_vectors(batch_size: int = Query(default=100, le=1000)) -> dict[str, Any]:
    """Rebuild the vector index for all published memories.

    Re-embeds every published memory and upserts into the vector store.
    Use after enabling embeddings or switching embedding models.
    """
    mgr = get_manager()
    result = mgr.rebuild_vector_index(batch_size=batch_size)
    return {"status": "ok", **result}


@app.post("/synthesize")
async def trigger_synthesize(cluster_id: str) -> dict[str, Any]:
    """Trigger LLM synthesis for a cluster."""
    mgr = get_manager()
    result = mgr.synthesize(cluster_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Cluster {cluster_id} not found or empty")
    return {
        "status": "ok",
        "draft_id": result.draft_id,
        "cluster_id": result.cluster_id,
        "source_coverage": result.source_coverage,
        "model_used": result.model_used,
    }


@app.post("/publish/{memory_id}")
async def publish_memory_endpoint(
    memory_id: str,
    skip_quality_check: bool = Query(default=False),
) -> dict[str, Any]:
    """Publish a memory to the vector index.

    When ``skip_quality_check=true``, bypasses the processed-status
    requirement so memories can be published directly from ``raw``
    status without an LLM pipeline. This enables search to work
    immediately in deployments without a configured LLM backend.

    ADR-0019 Phase A danger gate: publication ALWAYS passes the
    fail-closed danger-detector gate over the served projection and the
    title (prompt-injection patterns + high-confidence secrets).
    ``skip_quality_check`` does NOT exempt it — a positive signal or a
    scanner error refuses the publication (the record stays stored,
    zero-loss, and invisible); the endpoint then returns 400.
    """
    mgr = get_manager()
    result = mgr.publish(memory_id, skip_quality_check=skip_quality_check)
    if not result.published:
        raise HTTPException(
            status_code=400,
            detail=f"Publish failed for {memory_id} (status={result.previous_status})",
        )
    return {
        "status": "published",
        "memory_id": result.memory_id,
        "vector_indexed": result.vector_indexed,
    }


@app.post("/memories/{memory_id}/quarantine/release")
async def release_quarantine_endpoint(memory_id: str) -> dict[str, Any]:
    """Manually release a quarantined memory (ADR-0019 §5 terminality).

    Quarantine is terminal by design — this is the ONLY way out. The row
    returns to ``pipeline_state='failed'`` (not refined/pending): a
    quarantined projection requires review, and ``failed`` is the honest
    "needs a new cycle" resting state the daemon retries from with a
    fresh retry budget. 404 when the row is missing or not quarantined.
    """
    mgr = get_manager()
    if not mgr.release_quarantine(memory_id):
        raise HTTPException(
            status_code=404,
            detail=f"Memory {memory_id} not found or not quarantined",
        )
    return {"status": "released", "memory_id": memory_id, "pipeline_state": "failed"}


# ── DLQ (M5) ─────────────────────────────────────────────────────────────────


@app.get("/dlq")
async def list_dlq(
    task_label: str | None = None,
    ready_only: bool = False,
    limit: int = Query(default=50, le=500),
) -> list[dict[str, Any]]:
    """List Dead-Letter Queue entries."""
    mgr = get_manager()
    return mgr.dlq_list(task_label=task_label, ready_only=ready_only, limit=limit)


@app.post("/dlq/{dlq_id}/retry")
async def retry_dlq(dlq_id: str) -> dict[str, Any]:
    """Increment retry attempt for a DLQ entry."""
    mgr = get_manager()
    result = mgr.dlq_retry(dlq_id)
    return {"status": "retry_scheduled", "entry": result}


@app.delete("/dlq/{dlq_id}")
async def discard_dlq(dlq_id: str) -> dict[str, str]:
    """Permanently discard a DLQ entry."""
    mgr = get_manager()
    ok = mgr.dlq_discard(dlq_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"DLQ entry {dlq_id} not found")
    return {"status": "discarded", "dlq_id": dlq_id}


# ── Context Filter (M10) ─────────────────────────────────────────────────────


@app.post("/filter/{memory_id}")
async def apply_filter(memory_id: str, data: FilterRequest) -> dict[str, Any]:
    """Run the 5-stage context filter on a memory's raw_content.

    M1 (final review): issuance-gated twin — only `published`/`processed`
    memories are filterable into context (raw/archived refuse fail-closed),
    an optional caller `project` scope fails closed on mismatch, and the
    echoed `clean_content` is secret-scanned (refuse mode returns 403 with
    no content).
    """
    mgr = get_manager()
    result = mgr.issue_context_filter(
        memory_id,
        profile=data.profile,
        budget=data.budget,
        project=data.project,
        channel="api:/filter",
    )
    if result["status"] == "error":
        status_by_reason = {
            "not_found": 404,
            "no_content": 422,
            "status_gate": 422,
            "project_scope": 403,
            "refused": 403,
        }
        code = status_by_reason.get(str(result.get("reason")), 404)
        raise HTTPException(status_code=code, detail=result["error"])
    return result


# ── Tags aggregate (T-TAGS) ─────────────────────────────────────────────────


class TagCount(BaseModel):
    tag: str
    count: int


class TagsRenameRequest(BaseModel):
    """Request body for POST /tags/rename — mirrors ``vesma_tags_rename``."""

    from_prefix: str
    to_prefix: str
    subtypes: list[str] | None = None
    dry_run: bool = True
    project: str | None = None
    agent: str | None = None
    invalid_subtypes_to_legacy: bool = False


@app.get("/tags", response_model=list[TagCount])
async def list_tags() -> list[TagCount]:
    """Return all tags with their memory counts, sorted by count descending."""
    mgr = get_manager()
    raw: dict[str, int] = mgr.list_tags()
    # Sort explicitly here rather than relying on the storage-layer ORDER BY
    # surviving the dict round-trip / cache: count descending, then tag
    # ascending as a stable, deterministic tie-breaker.
    ordered = sorted(raw.items(), key=lambda kv: (-kv[1], kv[0]))
    return [TagCount(tag=t, count=c) for t, c in ordered]


@app.post("/tags/rename")
async def rename_tags(req: TagsRenameRequest) -> dict[str, Any]:
    """Bulk rename tags matching ``from_prefix:<subtype>`` → ``to_prefix:<subtype>``.

    Mirrors the ``vesma_tags_rename`` MCP tool and the ``vesma tags rename``
    CLI command. Safe: uses ``update_fields`` (plain UPDATE) so the FTS5
    external-content index stays consistent. ``dry_run=true`` by default —
    nothing is written unless the caller explicitly sets ``dry_run=false``.
    """
    _track_http_call()
    mgr = get_manager()
    return mgr.tags_rename(
        from_prefix=req.from_prefix,
        to_prefix=req.to_prefix,
        subtypes=req.subtypes,
        dry_run=req.dry_run,
        project=req.project,
        agent=req.agent,
        invalid_subtypes_to_legacy=req.invalid_subtypes_to_legacy,
    )


class TagsAddRequest(BaseModel):
    """Request body for POST /api/v1/tags/add — mirrors ``vesma_tags`` action="add"."""

    tags: list[str]
    dry_run: bool = True
    project: str | None = None
    agent: str | None = None


class TagsRemoveRequest(BaseModel):
    """Request body for POST /api/v1/tags/remove — mirrors ``vesma_tags`` action="remove"."""

    tags: list[str]
    wildcard: bool = False
    dry_run: bool = True
    project: str | None = None
    agent: str | None = None


def _tags_call(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run one bulk-tags operation, mapping contract errors to HTTP 422.

    The #407 twin discipline, applied up front to the NEW routes (#454
    tail; the #422/#432 defect class — contract ``ValueError`` leaking as
    a raw 500 — is NOT carried into new code): a ``TagContractError`` (a
    ``ValueError``) or any contract ``ValueError`` from the manager
    boundary maps to 422 with the SAME error string, matching the
    existing in-file fix pattern (``/context/rewrite`` maps tag-contract
    violations to 422). Per-memory contract refusals are NOT errors
    here: the manager reports them per row in the report's ``errors``
    list (the uniform ``vesma_tags`` report shape, MCP parity) — this
    wrapper is the fail-closed net for anything that escapes that path.
    """
    try:
        return fn()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/v1/tags/add")
async def add_tags(req: TagsAddRequest) -> dict[str, Any]:
    """Append tags to every memory matching the project/agent filter.

    REST twin of the ``vesma_tags`` MCP tool with ``action="add"``
    (#454 tail). Each tag must carry a prefix shape (contain ``":"``);
    the resulting per-memory tag set is re-validated in strict mode by the
    manager (the single enforcement path), so a contract-breaking tag is
    rejected per memory in the report's ``errors`` list instead of
    corrupting the store. ``dry_run=true`` by default — nothing is
    written unless the caller explicitly sets ``dry_run=false``. When
    neither ``project`` nor ``agent`` is set the operation spans ALL
    memories — scope it deliberately.
    """
    _track_http_call()
    mgr = get_manager()
    return _tags_call(
        lambda: mgr.tags_add(
            tags=req.tags,
            dry_run=req.dry_run,
            project=req.project,
            agent=req.agent,
        )
    )


@app.post("/api/v1/tags/remove")
async def remove_tags(req: TagsRemoveRequest) -> dict[str, Any]:
    """Remove tags from memories (exact match, or prefix match with ``wildcard``).

    REST twin of the ``vesma_tags`` MCP tool with ``action="remove"``.
    With ``wildcard=true`` each entry is treated as a prefix (``["gcw:"]``
    strips every ``gcw:*`` tag). The resulting per-memory tag set is
    re-validated in strict mode by the manager: removing the last
    ``project:`` / ``agent:`` / ``vesma:`` tag is rejected per memory in
    the report's ``errors`` list, never written. ``dry_run=true`` by
    default. Idempotent: a second run reports ``changed=0``.
    """
    _track_http_call()
    mgr = get_manager()
    return _tags_call(
        lambda: mgr.tags_remove(
            tags=req.tags,
            wildcard=req.wildcard,
            dry_run=req.dry_run,
            project=req.project,
            agent=req.agent,
        )
    )


# ── Traces (M6) ────────────────────────────────────────────────────────────────


@app.get("/traces")
async def list_traces(
    task_label: str | None = None,
    limit: int = Query(default=50, le=500),
) -> list[dict[str, Any]]:
    """Return pipeline trace records."""
    mgr = get_manager()
    rows = mgr.sqlite.list_traces(task_label=task_label, limit=limit)
    return [r.model_dump(mode="json") for r in rows]


# ── Path-scoped rules ingest (M8) ────────────────────────────────────────────


@app.post("/rules/ingest")
async def ingest_rules(data: RuleIngestRequest) -> dict[str, Any]:
    """Scan a directory for `*.instructions.md` files and ingest them as published memories."""
    mgr = get_manager()
    results = mgr.ingest_path_scoped_rules(
        data.rules_dir,
        project=data.project,
        agent=data.agent,
        pattern=data.pattern,
    )
    return {"status": "ok", "processed": len(results), "results": results}


@app.delete("/rules/ingest")
async def remove_rule(data: RuleRemoveRequest) -> dict[str, Any]:
    """Remove the Memory associated with a rule file."""
    mgr = get_manager()
    result = mgr.remove_path_scoped_rule(data.file_path)
    if not result["removed"]:
        raise HTTPException(status_code=404, detail=f"Rule for {data.file_path} not found")
    return {"status": "removed", **result}


# ── Auto-collect tracker (HTTP-local, mirrors MCP _checkpoint_tracker) ──────────

_auto_collect_tracker = {"calls_since_save": 0, "last_save_ts": 0.0}
_auto_collect_state = {
    "enabled": os.environ.get("VESMA_AUTO_COLLECT", "").lower() in ("true", "1", "yes", "on"),
}
_auto_collect_lock = threading.Lock()


def _track_http_call(is_save: bool = False) -> None:
    """Track HTTP memory-work calls for the auto-collect signal vector."""
    with _auto_collect_lock:
        if is_save:
            _auto_collect_tracker["calls_since_save"] = 0
            _auto_collect_tracker["last_save_ts"] = time.monotonic()
        else:
            _auto_collect_tracker["calls_since_save"] += 1


def _http_remind_calls() -> int:
    return 6 if _auto_collect_state["enabled"] else 12


def _http_remind_secs() -> int:
    return 480 if _auto_collect_state["enabled"] else 900


# ── Session context (save/recall) ──────────────────────────────────────────────


class SaveContextRequest(BaseModel):
    """Request body for POST /context/save — mirrors ``vesma_save_context``.

    Fields accept either a string or a list of strings. When a list is
    provided, items are joined with newlines to form the markdown section
    body. This matches the Hermes plugin schema which declares these as
    ``type: array, items: {type: string}`` and the MCP tool which accepts
    free-form strings (bullet lists).

    vesma #251 D0 — optional ``agent``/``session`` are the validated
    identity channel (agent defaults to ``"user"``, today's behaviour);
    validation, session→agent binding and dedup live in
    ``MemoryManager.save_checkpoint`` (single authority).
    """

    project: str
    goals: str | list[str] | None = None
    completed: str | list[str] | None = None
    in_progress: str | list[str] | None = None
    decisions: str | list[str] | None = None
    context: str | list[str] | None = None
    agent: str | None = None
    session: str | None = None
    # F2 (epic #308, ADR-0027 Phase 2) — the write-side task switcher:
    # the bare slug, minted as the ``task:<slug>`` tag on the checkpoint
    # at the single manager save boundary (at most one task per record).
    # Normalized / fail-loud there (the #407 canon); ValueError → 400.
    task: str | None = None
    # vesma-canon v1.0.0 (ADR-0003 obligation 4) — the per-call
    # override of the server-configured checkpoint body language
    # (``vesma.checkpoint_language``); validated at the manager
    # boundary (canon enum, ValueError → 400).
    language: Literal["ru", "en"] | None = None


class RecallContextRequest(BaseModel):
    """Request body for POST /context/recall — mirrors ``vesma_recall_context``."""

    project: str
    query: str | None = None
    # F2 (epic #308): the read-side task switcher — byte-identical to the
    # checkpoint tag filter plus ``task:<slug>`` (the F1 arm-C surface);
    # normalized / fail-loud at the manager boundary (ValueError → 400).
    task: str | None = None
    limit: int = 5


class AssembleContextRequest(BaseModel):
    """Request body for POST /context/assemble — mirrors ``vesma_assemble_context``.

    ADR-0017 D1 provider contract. ``mode`` carries both axes on one
    parameter: delivery (``sync`` default / ``async`` = store + handle) and
    contentType (``code`` / ``prose`` filter recall candidates by the
    content type captured at ingest). Boundary validation of the values
    lives in the manager (single authority); this endpoint maps a
    ``ValueError`` to HTTP 422.
    """

    session: str
    project: str
    file: str | None = None
    budget: int = Field(default=2048, ge=1, le=1_000_000)
    mode: str = "sync"
    expand_ccr: bool = False
    async_handle: str | None = None
    # A2 review F2 — pairs with session as the issuer context for the
    # strict-mode CCR expansion gate.
    agent: str | None = None


@app.post("/context/save", status_code=201)
async def save_context(req: SaveContextRequest) -> dict[str, Any]:
    """Save a session checkpoint memory tagged ``vesma:checkpoint``.

    Mirrors the ``vesma_save_context`` MCP tool: identity validation,
    session→agent binding (mismatch → 409), issuer-keyed dedup and the
    trivial-reject all live in ``MemoryManager.save_checkpoint``; this
    endpoint only maps errors to HTTP codes (ValueError → 400).
    """
    mgr = get_manager()
    fields: dict[str, str | None] = {}
    for field in CHECKPOINT_FIELDS:
        val = getattr(req, field)
        # Accept both str and list[str] — join lists with newlines.
        fields[field] = "\n".join(val) if isinstance(val, list) else val
    try:
        memory, duplicate = mgr.save_checkpoint(
            fields,
            project=req.project,
            agent=req.agent,
            session=req.session,
            task=req.task,
            memory_type=MemoryType.SESSION_CONTEXT,
            language=req.language,
        )
    except SessionAgentMismatchError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _track_http_call(is_save=True)
    # Response shape is additive: "duplicate" joins the legacy keys.
    return {
        "status": "saved",
        "id": str(memory.id),
        "title": memory.auto_title(),
        "duplicate": duplicate,
    }


@app.post("/context/recall")
async def recall_context(req: RecallContextRequest) -> dict[str, Any]:
    """Recall the most recent checkpoint memories for a project.

    Mirrors the ``vesma_recall_context`` MCP tool: the project slug is
    normalized at the manager's query boundary (vesma #400) and an
    unsalvageable slug raises ``ValueError`` there — mapped to HTTP 400
    here, mirroring the save twin's mapping above.
    """
    _track_http_call()
    mgr = get_manager()
    try:
        memories = mgr.recall_context(
            project=req.project, query=req.query, task=req.task, limit=req.limit
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not memories:
        return {
            "project": req.project,
            "checkpoints": [],
            "message": "No context found. Start by saving context with POST /context/save.",
        }
    # ADR-0018 P1-b review (F2a): channel symmetry — the MCP twin
    # vesma_recall_context scans at issuance, so this endpoint does too
    # (both echoed strings: content and title; refuse mode drops the
    # checkpoint, logged with the memory id).
    checkpoints = []
    for m in memories:
        scan = mgr.scan_issuance_item(
            m.effective_content(),
            title=m.auto_title(),
            context=f"api:/context/recall:{m.id}",
        )
        if scan.refused:
            continue
        item = {
            "id": m.id,
            "title": scan.title,
            "content": scan.content,
            "tags": m.tags,
            "created_at": m.created_at.isoformat(),
            "redactions": scan.redactions,
        }
        if scan.redactions:
            item["redacted_patterns"] = scan.redacted_patterns
        checkpoints.append(item)
    return {"project": req.project, "checkpoints": checkpoints}


@app.post("/context/assemble")
async def assemble_context(req: AssembleContextRequest) -> dict[str, Any]:
    """Assemble the model-facing context block (ADR-0017 D1, vesma #125).

    Mirrors the ``vesma_assemble_context`` MCP tool over the same manager
    path: fixed pipeline (recall → optional CCR expansion → filter →
    MANDATORY secret scan → CacheAligner → token budget), provenance on
    every injected block, per-block redaction counts and token stats.
    ``mode='async'`` returns a handle envelope; pass ``async_handle`` on a
    later call to fetch the stored result. ``agent`` (A2 review F2) pairs
    with ``session`` as the issuer context for the strict-mode CCR
    expansion gate (``ccr.validate_markers``): without it a strict
    deployment skips expansion of issuer-stamped markers (the marker
    stays; legacy NULL-issuer rows still expand).
    """
    _track_http_call()
    mgr = get_manager()
    try:
        return mgr.assemble_context(
            session=req.session,
            project=req.project,
            file=req.file,
            budget=req.budget,
            mode=req.mode,
            expand_ccr=req.expand_ccr,
            async_handle=req.async_handle,
            agent=req.agent,
        )
    except ValueError as exc:
        # Boundary validation (session/project/mode/budget/async_handle).
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class ContextRewriteRequest(BaseModel):
    """Request body for POST /context/rewrite — mirrors ``vesma_context_rewrite``."""

    content: str
    project: str
    agent: str
    session: str | None = None
    supersedes: str | None = None
    diff: str | None = None
    include_marker: bool = False


@app.post("/context/rewrite")
async def context_rewrite(req: ContextRewriteRequest) -> dict[str, Any]:
    """Handle one ``on_context_rewrite`` lifecycle event (ADR-0018, #125 W2).

    Mirrors the ``vesma_context_rewrite`` MCP tool over the same manager
    path: the original of the replaced context block is stored to LTM via
    the normal knowledge pipeline (raw → published gating, write-path
    secret scan), idempotent by content-addressed event key, version-less
    (replacement lineage is an optional ``supersedes`` edge). HTTP 200 for
    both ``stored`` and ``deduplicated`` receipts — the event is
    idempotent, so re-delivery is not a new resource (201 would lie).
    """
    _track_http_call()
    mgr = get_manager()
    try:
        return mgr.context_rewrite(
            content=req.content,
            project=req.project,
            agent=req.agent,
            session=req.session,
            supersedes=req.supersedes,
            diff=req.diff,
            include_marker=req.include_marker,
        )
    except ContextRewriteRateLimitError as exc:
        # W2 review F1: backpressure maps to 429, not 500/422 — the
        # harness can distinguish "retry later" from "fix the payload".
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        # Boundary validation + size caps + tag-contract violations
        # (strict mode) + supersedes not found in this project.
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class LedgerFlushRequest(BaseModel):
    """Request body for POST /context/ledger/flush (VESMA-R14.1, design W4).

    One batch = one transaction span = one rate-limit check. ``anchor``
    (the opening snapshot, role ``anchor``, once per session) and
    ``diffs`` (ordered new material) are the R14.1 core; ``summary`` /
    ``close_note`` map to the ``compact-summary`` / ``close`` roles.
    ``priority="compact"`` is the compact-flush class — it is checked
    against the SEPARATE priority quota buckets only, never against the
    normal ones (the anti-deadlock requirement: a compact-boundary flush
    must not be refused by the ledger's own anti-spam).
    """

    project: str
    agent: str
    session: str
    anchor: str | None = None
    diffs: list[str] | None = None
    summary: str | None = None
    close_note: str | None = None
    priority: str = "normal"


@app.post("/context/ledger/flush")
async def ledger_flush(req: LedgerFlushRequest) -> dict[str, Any]:
    """Store one batch into the Session Context Ledger (VESMA-R14.1, W4).

    Mirrors ``MemoryManager.ledger_flush``: at-rest redaction on a
    scan-hit (the persisted form is the REDACTED bytes; the receipt's
    ``content_hash`` values are over exactly those bytes — the
    byte-verify handle), content-hash dedup before quota consumption,
    two-class rate limiting, global byte backpressure. HTTP 200 for
    both ``stored`` and ``deduplicated`` receipts (idempotent by
    content hash, the rewrite precedent). The kill switch (global knob
    or per-project opt-out) answers 409 — configuration, not payload. A
    ``close_note`` batch (the R14.4 close plane) is identity-bound: a
    caller agent that is not the session's bound owner answers 403
    (SecE P2-1 — close is not "any bearer closes any session").
    """
    _track_http_call()
    mgr = get_manager()
    try:
        return mgr.ledger_flush(
            project=req.project,
            agent=req.agent,
            session=req.session,
            anchor=req.anchor,
            diffs=req.diffs,
            summary=req.summary,
            close_note=req.close_note,
            priority=req.priority,
        )
    except (LedgerRateLimitError, LedgerBackpressureError) as exc:
        # Quota and byte-ceiling are BOTH backpressure: 429, not 500/422.
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except LedgerCloseForbiddenError as exc:
        # SecE R14.4 P2-1: a close by an agent that is not the session's
        # bound owner — Forbidden. Not retryable (429) and not fixable by
        # editing the payload (422): only the owning agent may close.
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LedgerDisabledError as exc:
        # Kill switch is a configuration conflict, not a payload error
        # (422 would tell the harness to fix the payload — it cannot).
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        # Boundary validation: identity shape, size caps, batch cap,
        # anchor conflicts, scanner-unavailable refusal.
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ── Lifecycle hooks (ADR-0017 D1 / ADR-0018, #125 Wave 3) ─────────────────────


class HooksRequest(BaseModel):
    """Request body for POST /hooks/{action} — mirrors ``vesma_hooks``.

    One shared body for the four actions (they share the mandatory
    session/project/agent identity spine); per-action fields are
    validated by the hooks module, so an irrelevant field for the
    requested action is simply ignored. ``ValueError`` from the hooks
    boundary maps to HTTP 422; the ``session_start`` ledger refusals
    map to 429 (quota) / 409 (kill switch) — the flush route's
    contract.
    """

    session: str
    project: str
    agent: str
    # pre_llm_call
    context_hint: str | None = None
    file: str | None = None
    budget: int = Field(default=2048, ge=1, le=1_000_000)
    # pre_llm_call (ADR-0027 Phase 0, epic #308) — the bare task slug;
    # narrows recall to rows carrying task:<slug> (intersection
    # doctrine, tail-only). Ignored by the other actions.
    task: str | None = None
    # on_session_start
    limit: int = Field(default=5, ge=1, le=100)
    # post_tool_call
    tool_name: str | None = None
    output_text: str | None = None
    auto_compress: bool | None = None
    profile: str | None = None
    # post_tool_call (ADR-0053 B1.2): the per-call synchronous compression
    # budget in ms (absent = the hooks.post_tool_call_deadline_ms knob,
    # default 300; 0 disables the timebox).
    deadline_ms: float | None = Field(default=None, ge=0)
    # pre_llm_call / on_session_start (vesma #254 awareness composition).
    # ADR-0035 W1: None (field absent) resolves to the mode-linked
    # default inside the awareness-capable hooks — canary/on compose by
    # default; an explicit boolean always wins.
    include_awareness: bool | None = None
    # session_start (R14.3 compact bridge): the harness SessionStart
    # envelope. Snake and camel spellings are BOTH accepted (the
    # harness emits camelCase probe fields; the probe verdict
    # 854cb469 names session_id/sessionId duplicates). The hook
    # function is the single validation authority — these fields only
    # carry the payload over the wire.
    source: str | None = None
    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )
    cwd: str | None = None
    model: str | None = None
    timestamp: str | None = None
    hook_event_name: str | None = Field(
        default=None, validation_alias=AliasChoices("hook_event_name", "hookEventName")
    )


@app.post("/hooks/{action}")
async def run_hook(action: str, req: HooksRequest) -> dict[str, Any]:
    """Run one lifecycle hook (ADR-0017 D1 / ADR-0018, #125 Wave 3).

    Mirrors the ``vesma_hooks`` MCP tool over the same manager path via
    the shared ``dispatch_hook`` router: ``pre_llm_call`` (assemble the
    pre-model-call injection block, sync), ``on_session_start`` (recall
    recent checkpoints, scanned at issuance on this channel),
    ``session_start`` (R14.3 compact bridge — INGEST the harness
    SessionStart event into the ledger; ledger quota refusals map to
    429 and the kill switch to 409, the same contract as the flush
    route), ``post_tool_call`` (autocompression entry point — identity
    mandate A2 N2: the compress call always threads the caller's
    agent+session onto the cache row). Unknown action → 404
    (resource-shaped path segment); hook boundary violations → 422.
    """
    _track_http_call()
    mgr = get_manager()
    if action not in HOOK_ACTIONS:
        valid = ", ".join(HOOK_ACTIONS)
        raise HTTPException(status_code=404, detail=f"unknown hook action; valid: {valid}")
    event: dict[str, Any] | None = None
    if action == "session_start":
        # The normalized SessionStart envelope (snake/camel aliases
        # already applied by the body model); None-valued fields stay
        # out — the hook validates what arrives.
        event = {
            key: value
            for key, value in (
                ("hook_event_name", req.hook_event_name),
                ("source", req.source),
                ("session_id", req.session_id),
                ("cwd", req.cwd),
                ("model", req.model),
                ("timestamp", req.timestamp),
            )
            if value is not None
        }
    try:
        return dispatch_hook(
            mgr,
            action=action,
            session=req.session,
            project=req.project,
            agent=req.agent,
            context_hint=req.context_hint,
            file=req.file,
            budget=req.budget,
            task=req.task,
            limit=req.limit,
            tool_name=req.tool_name,
            output_text=req.output_text,
            auto_compress=req.auto_compress,
            profile=req.profile,
            include_awareness=req.include_awareness,
            deadline_ms=req.deadline_ms,
            event=event,
        )
    except (LedgerRateLimitError, LedgerBackpressureError) as exc:
        # session_start flushes through the ledger: quota and byte
        # ceiling are backpressure — 429 (retry later), never 500.
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except LedgerDisabledError as exc:
        # Kill switch: a configuration conflict (the harness cannot fix
        # the payload) — 409, the flush route's contract.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        # Per-hook boundary validation (identity, per-action args).
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ── nhi-15 wave 1: harness turn-usage signals (the money plane) ────────────────
# Slice nhi-15-money-metrics-baseline (2026-10-08). SELF-CONTAINED slice
# block: everything the write path needs lives between these markers —
# the parallel api/main.py lanes are untouched. The endpoint accepts ONE
# harness signal (one Stop event → the turns of ONE harness session) and
# hands it to the sidecar's ``turn_usage`` table through
# ``MetricsStore.record_turn_usage_batch``; dedup is the store's
# ``(harness_id, session, turn_id)`` unique index, so replays are
# idempotent and money baselines stay comparable ACROSS harnesses
# (owner directive 2026-10-09).

#: Body cap for one signal — a 500-turn batch is a few KB; 1 MB is a
#: generous ceiling that still bounds request memory (DoS posture).
_TURN_SIGNAL_MAX_BODY_BYTES = 1_000_000
#: Fixed-window rate cap per harness_id (signals/minute). Each Stop
#: event posts once; 120/min is orders of magnitude above honest use.
_TURN_SIGNAL_RATE_LIMIT = 120
_TURN_SIGNAL_RATE_WINDOW_S = 60.0
#: Bounded registry — never grows without bound across harnesses.
_TURN_RATE_MAX_KEYS = 1024
_turn_signal_rate: dict[str, tuple[float, int]] = {}
_turn_rate_lock = threading.Lock()


class TurnUsageTurnIn(BaseModel):
    """One billed turn inside a turn-usage signal (nhi-15 wave 1)."""

    turn_id: str = Field(min_length=1, max_length=128)
    ts: float  # epoch SECONDS (sidecar convention; ms is the harness side)
    model: str | None = Field(default=None, max_length=128)
    status: Literal["completed", "error", "cancelled", "other"] = "completed"
    input: int = Field(default=0, ge=0, le=10**12)
    cached_read: int = Field(default=0, ge=0, le=10**12)
    cached_write: int = Field(default=0, ge=0, le=10**12)
    output: int = Field(default=0, ge=0, le=10**12)
    reasoning: int = Field(default=0, ge=0, le=10**12)
    # CodeMode wave 0 (M2/M3): the harness-reported number of model
    # requests in this turn. OPTIONAL forever (absent = NULL — legacy
    # harnesses stay legal); the M2 median line joins it from turn_usage.
    requests: int | None = Field(default=None, ge=0, le=10**12)


class TurnUsageSignalIn(BaseModel):
    """Body of POST /signals/turn-usage — one harness, one session."""

    harness_id: str = Field(min_length=1, max_length=64)
    session: str = Field(min_length=1, max_length=128)
    project: str | None = Field(default=None, max_length=128)
    agent: str | None = Field(default=None, max_length=128)
    turns: list[TurnUsageTurnIn] = Field(min_length=1, max_length=500)


def _turn_rate_allow(harness_id: str, now: float) -> bool:
    """Fixed-window per-harness rate gate (in-process, bounded registry)."""
    with _turn_rate_lock:
        if len(_turn_signal_rate) > _TURN_RATE_MAX_KEYS:
            # Evict expired windows first; a pathological harness flood
            # beyond that drops the OLDEST keys (bounded memory always).
            for key in [
                k
                for k, (window, _) in _turn_signal_rate.items()
                if now - window >= _TURN_SIGNAL_RATE_WINDOW_S
            ]:
                del _turn_signal_rate[key]
            while len(_turn_signal_rate) > _TURN_RATE_MAX_KEYS:
                _turn_signal_rate.pop(next(iter(_turn_signal_rate)))
        entry = _turn_signal_rate.get(harness_id)
        if entry is None or now - entry[0] >= _TURN_SIGNAL_RATE_WINDOW_S:
            _turn_signal_rate[harness_id] = (now, 1)
            return True
        if entry[1] >= _TURN_SIGNAL_RATE_LIMIT:
            return False
        _turn_signal_rate[harness_id] = (entry[0], entry[1] + 1)
        return True


@app.post("/signals/turn-usage", status_code=202)
async def post_turn_usage_signal(request: Request) -> dict[str, Any]:
    """Record one harness turn-usage signal into the money plane (nhi-15).

    Fire-and-forget telemetry for harness hooks: a Stop handler posts
    its OWN session's turns with a ``harness_id`` slug; the sidecar
    dedups on ``(harness_id, session, turn_id)``. Returns
    ``202 {"accepted": N, "deduped": M}`` — ``deduped`` counts the
    replays the unique index absorbed. Oversized bodies → 413 (checked
    on the RAW body, BEFORE model parsing); a harness exceeding the
    per-harness rate cap → 429; validation refusals (shape/identity) →
    422 with the contract message; a disabled metrics plane → 503. No
    body content is ever logged.
    """
    _track_http_call()
    # The size cap fires on the RAW body: model parsing would otherwise
    # answer a 2 MB flood with a 422 before any cap saw it.
    raw_len = request.headers.get("content-length", "")
    if raw_len.isdigit() and int(raw_len) > _TURN_SIGNAL_MAX_BODY_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"turn-usage signal exceeds {_TURN_SIGNAL_MAX_BODY_BYTES} bytes",
        )
    body = await request.body()
    if len(body) > _TURN_SIGNAL_MAX_BODY_BYTES:  # chunked / missing header leg
        raise HTTPException(
            status_code=413,
            detail=f"turn-usage signal exceeds {_TURN_SIGNAL_MAX_BODY_BYTES} bytes",
        )
    try:
        req = TurnUsageSignalIn.model_validate_json(body)
    except ValidationError as exc:
        # FastAPI's automatic body parsing is bypassed above, so the
        # 422 contract is rendered by hand — same shape, our message.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not _turn_rate_allow(req.harness_id, time.time()):
        raise HTTPException(
            status_code=429,
            detail=(
                f"turn-usage rate cap exceeded for harness {req.harness_id!r}"
                f" (max {_TURN_SIGNAL_RATE_LIMIT}/min)"
            ),
        )
    store = getattr(get_manager(), "_vitals_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="metrics plane unavailable (disabled)")
    turn_payloads = [
        {
            "turn_id": t.turn_id,
            "ts": t.ts,
            "model": t.model,
            "status": t.status,
            "input_tokens": t.input,
            "cached_read_tokens": t.cached_read,
            "cached_write_tokens": t.cached_write,
            "output_tokens": t.output,
            "reasoning_tokens": t.reasoning,
            "requests": t.requests,
        }
        for t in req.turns
    ]
    try:
        result = store.record_turn_usage_batch(
            harness_id=req.harness_id,
            session=req.session,
            project=req.project,
            agent=req.agent,
            turns=turn_payloads,
        )
    except ValueError as exc:
        # Store-side contract refusal (newline in identity slugs etc.) —
        # same caller-facing discipline as the hooks boundary.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=503, detail="metrics plane write failed")
    accepted, deduped = result
    # CodeMode wave 0 (M11/A-6): shadow coverage — classify the committed
    # turns from server-side signals and write coverage rows. AFTER the
    # money write, guarded + fully non-fatal inside the manager: the
    # response body below is IDENTICAL whether shadow runs or not.
    with suppress(Exception):  # belt and braces — the manager swallows too
        get_manager().record_turn_usage_shadow(
            harness_id=req.harness_id,
            session=req.session,
            turns=turn_payloads,
            project=req.project,
            agent=req.agent,
        )
    return {"accepted": accepted, "deduped": deduped}


# ── end nhi-15 wave 1 turn-usage signal block ──────────────────────────────────
# ── ADR-0053 B1.3: harness tool-call channel signals (the n-side of the ───────
# ── n↔m reconciliation). SELF-CONTAINED slice block, the turn-usage    ────────
# ── block's shape: the B1.1 wrapper periodically POSTs its per-session ────────
# ── call counter chunk; the row lands in ``codemode_channel``          ────────
# ── (kind='signal') through ``MetricsStore.record_codemode_channel_signal``.
# ── C3: ``harness_id``/``session`` exist in the body for the RATE GATE ────────
# ── only — no identity column is persisted anywhere (the verb-ledger   ────────
# ── C3 posture). No dedup: a signal row is an append-only count chunk, ────────
# ── the wrapper advances its window only after a 202 (a replay is a    ────────
# ── rare crash-in-commit case and the drift threshold tolerates it).   ────────

#: Body cap for one channel signal (the turn-usage precedent; a signal
#: is a handful of integers — 1 MB is a generous DoS-bound ceiling).
_CHANNEL_SIGNAL_MAX_BODY_BYTES = 1_000_000
#: Fixed-window rate cap per harness_id (signals/minute). The wrapper
#: fires at most one signal per PostToolUse call and only every ≥20
#: calls / ≥600 s — 120/min is orders of magnitude above honest use.
_CHANNEL_SIGNAL_RATE_LIMIT = 120
_CHANNEL_SIGNAL_RATE_WINDOW_S = 60.0
#: Bounded registry — never grows without bound across harnesses.
_CHANNEL_RATE_MAX_KEYS = 1024
_channel_signal_rate: dict[str, tuple[float, int]] = {}
_channel_rate_lock = threading.Lock()


class ToolCallSignalIn(BaseModel):
    """Body of POST /signals/tool-calls — one client counter chunk (B1.3)."""

    harness_id: str = Field(min_length=1, max_length=64)
    session: str = Field(min_length=1, max_length=128)
    # The client's process-local monotonic signal number (diagnostic
    # watermark on the reconcile side; not an identity — C3).
    seq: int = Field(ge=0, le=10**12)
    # The client window's start (epoch seconds) — carried for operator
    # diagnostics in the response log line; never persisted.
    since_ts: float | None = None
    # n: channel entries attempted in the client window.
    n: int = Field(ge=0, le=10**12)
    # How many of them never reached the core (POST failed/timed out/
    # non-2xx) — the client-side transport_error count.
    transport_errors: int = Field(default=0, ge=0, le=10**12)
    # The transport-failure class counts (closed slug domain — the
    # sink's fail-closed gate refuses anything outside).
    reason_counts: dict[str, int] = Field(default_factory=dict)


def _channel_rate_allow(harness_id: str, now: float) -> bool:
    """Fixed-window per-harness rate gate (the turn-usage twin)."""
    with _channel_rate_lock:
        if len(_channel_signal_rate) > _CHANNEL_RATE_MAX_KEYS:
            for key in [
                k
                for k, (window, _) in _channel_signal_rate.items()
                if now - window >= _CHANNEL_SIGNAL_RATE_WINDOW_S
            ]:
                del _channel_signal_rate[key]
            while len(_channel_signal_rate) > _CHANNEL_RATE_MAX_KEYS:
                _channel_signal_rate.pop(next(iter(_channel_signal_rate)))
        entry = _channel_signal_rate.get(harness_id)
        if entry is None or now - entry[0] >= _CHANNEL_SIGNAL_RATE_WINDOW_S:
            _channel_signal_rate[harness_id] = (now, 1)
            return True
        if entry[1] >= _CHANNEL_SIGNAL_RATE_LIMIT:
            return False
        _channel_signal_rate[harness_id] = (entry[0], entry[1] + 1)
        return True


@app.post("/signals/tool-calls", status_code=202)
async def post_tool_calls_signal(request: Request) -> dict[str, Any]:
    """Record one harness tool-call channel signal (ADR-0053 B1.3).

    Fire-and-forget telemetry for the B1.1 wrapper: one per-session
    counter chunk lands as a ``codemode_channel`` signal row; the B1.3
    manager job reconciles the summed n against the server-processed m
    rows. Returns ``202 {"accepted": 1}``. Oversized bodies → 413
    (checked on the RAW body, BEFORE model parsing); a harness exceeding
    the per-harness rate cap → 429; validation refusals (shape, the
    closed reason-slug domain) → 422 with the contract message; a
    disabled metrics plane → 503. No body content is ever logged.
    """
    _track_http_call()
    # The size cap fires on the RAW body (the turn-usage precedent).
    raw_len = request.headers.get("content-length", "")
    if raw_len.isdigit() and int(raw_len) > _CHANNEL_SIGNAL_MAX_BODY_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"tool-calls signal exceeds {_CHANNEL_SIGNAL_MAX_BODY_BYTES} bytes",
        )
    body = await request.body()
    if len(body) > _CHANNEL_SIGNAL_MAX_BODY_BYTES:  # chunked / missing header leg
        raise HTTPException(
            status_code=413,
            detail=f"tool-calls signal exceeds {_CHANNEL_SIGNAL_MAX_BODY_BYTES} bytes",
        )
    try:
        req = ToolCallSignalIn.model_validate_json(body)
    except ValidationError as exc:
        # The 422 contract is rendered by hand (body parsing bypassed above).
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not _channel_rate_allow(req.harness_id, time.time()):
        raise HTTPException(
            status_code=429,
            detail=(
                f"tool-calls rate cap exceeded for harness {req.harness_id!r}"
                f" (max {_CHANNEL_SIGNAL_RATE_LIMIT}/min)"
            ),
        )
    store = getattr(get_manager(), "_vitals_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="metrics plane unavailable (disabled)")
    try:
        row_id = store.record_codemode_channel_signal(
            seq=req.seq,
            count=req.n,
            transport_errors=req.transport_errors,
            reasons=req.reason_counts,
        )
    except ValueError as exc:
        # Store-side contract refusal (reason-slug domain etc.) — 422.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if row_id is None:
        raise HTTPException(status_code=503, detail="metrics plane write failed")
    return {"accepted": 1}


# ── end ADR-0053 B1.3 tool-calls signal block ──────────────────────────────────
# ── Situation brief (nhi-9/nhi-14, NOTAM form) ────────────────────────────────
# ── [ambient-brief slice] everything in THIS block belongs to nhi-9; other ───
# ── lines own their own sections — do not edit across the marker. ─────────────


class AmbientBriefRequest(BaseModel):
    """Request body for POST /ambient/brief — mirrors ``vesma_ambient_brief``."""

    # Cascade P2-3: identity length caps at the REST input — a giant
    # string would land verbatim in the brief-cache key and the store's
    # index paths. A legit slug is far below the envelope; violations
    # are a pydantic 422 before any manager touch.
    session: str = Field(min_length=1, max_length=IDENTITY_MAX_CHARS)
    project: str = Field(min_length=1, max_length=IDENTITY_MAX_CHARS)
    agent: str = Field(min_length=1, max_length=IDENTITY_MAX_CHARS)
    layer: Literal["state", "delta"] = "state"
    budget: int = Field(default=450, ge=0, le=450)
    # The change token from a previous response: matching the current
    # store state yields 304 (the server-side dedup contract — the
    # harness never re-injects an unchanged brief).
    state_id: str | None = None


class AmbientBriefMeta(BaseModel):
    """Typed meta of the brief composition (fixed shape, optional extras)."""

    layer: str
    redactions: int
    foreign_share: float
    tokens_est: int
    rate_limited: bool = False
    degraded: bool = False
    sterile: bool = False
    cached: bool = False
    # state-layer extras
    red_flags: int | None = None
    neighbors: int | None = None
    quiet: bool | None = None
    truncated: bool | None = None
    # The original composition moment (ISO-8601 UTC; cascade Q-P2-2):
    # ages inside a cached brief are frozen at compose time for the
    # life of the state_id — this is the honest staleness signal.
    composed_at: str | None = None
    # MCP-side short-circuit marker (cascade Q-P2-3); never set on REST
    # (REST answers 304 for the same case).
    unchanged: bool | None = None
    # delta-layer extras
    heartbeat_state: str | None = None
    degraded_reason: str | None = None


class AmbientBriefResponse(BaseModel):
    """Typed response of POST /ambient/brief — the harness contract.

    ``tail`` is the delta-layer envelope when a delta exists (None on
    the state layer — a state pull never consumes the heartbeat
    cursor); the brief itself is placed LAST by the harness (tail-LAST,
    ADR-0028) — placement is the client's duty, the server only
    separates the fields.
    """

    brief: str
    state_id: str
    sections: list[str]
    meta: AmbientBriefMeta
    tail: str | None = None


# ── Stale-poll ledger (cascade P2-2) ──────────────────────────────────────────
#
# The 304 branch must not be free change-detection: an unbounded poll
# loop spending nothing but a compose-shaped hole in the ledger starves
# every other awareness consumer. Consecutive 304s per caller identity
# are counted; past the limit the poll degrades to 429 (a fresh 200
# resets the count). The table is bounded — identities beyond the cap
# are evicted wholesale (a worst-case miss just re-counts from zero).

_STALE_POLL_LIMIT: Final[int] = 32
_STALE_POLL_MAX_IDENTITIES: Final[int] = 4096
_STALE_POLL_LOCK = threading.Lock()
_stale_polls: dict[tuple[str, str, str], int] = {}


def _stale_poll_hit(project: str, agent: str, session: str) -> bool:
    """Count one 304 for the identity; True when the limit is exceeded."""
    key = (project, agent, session)
    with _STALE_POLL_LOCK:
        count = _stale_polls.get(key, 0) + 1
        if count > _STALE_POLL_LIMIT:
            _stale_polls[key] = 0  # restart the window — back off, then retry
            return True
        if len(_stale_polls) >= _STALE_POLL_MAX_IDENTITIES:
            _stale_polls.clear()
        _stale_polls[key] = count
        return False


def _stale_poll_reset(project: str, agent: str, session: str) -> None:
    """A fresh (200) composition clears the identity's stale streak."""
    with _STALE_POLL_LOCK:
        _stale_polls.pop((project, agent, session), None)


def reset_stale_poll_ledger() -> None:
    """Test/admin hook: drop the whole stale-poll ledger."""
    with _STALE_POLL_LOCK:
        _stale_polls.clear()


@app.post("/ambient/brief", response_model=AmbientBriefResponse)
async def ambient_brief(
    req: AmbientBriefRequest,
    if_none_match: str | None = Header(default=None),
) -> Response:
    """Compose the situation brief (nhi-9) — REST twin of ``vesma_ambient_brief``.

    ONE compose function (:func:`vesma.ambient.compose_ambient`) serves
    both legs — the MCP↔REST parity contract is byte-identity of
    ``brief`` for the same store state and clock. ``state_id`` (request)
    or ``If-None-Match`` matching the current store state yields **304
    Not Modified** with no body (quiet = zero work; the brief is served
    from the in-process (identity, budget, state_id) LRU otherwise);
    after 32 consecutive 304s the poll degrades to **429** (cascade
    P2-2 — change-detection is not free). Boundary violations
    (identity-less calls) map to 422.
    """
    _track_http_call()
    mgr = get_manager()
    try:
        result = compose_ambient(
            mgr,
            req.layer,
            session=req.session,
            project=req.project,
            agent=req.agent,
            budget=req.budget,
            now=surface_now(),
        )
    except ValueError as exc:
        # Boundary validation (identity, layer, budget, clock contract).
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    current = str(result.get("state_id", ""))
    inm = if_none_match.strip().strip('"') if if_none_match else None
    if (req.state_id is not None and req.state_id == current) or (inm == current and inm):
        if _stale_poll_hit(req.project, req.agent, req.session):
            raise HTTPException(
                status_code=429,
                detail=(
                    f"stale poll: state unchanged after {_STALE_POLL_LIMIT} "
                    "consecutive pulls — back off; the counter restarts"
                ),
            )
        return Response(status_code=304)
    _stale_poll_reset(req.project, req.agent, req.session)
    payload = AmbientBriefResponse(**result)
    return JSONResponse(
        content=json.loads(payload.model_dump_json()),
        headers={"ETag": f'"{payload.state_id}"'},
    )


# ── [ambient-brief slice] end of block ────────────────────────────────────────


# ── Reversible content compression (CCR) ───────────────────────────────────────


class CompressRequest(BaseModel):
    """Request body for POST /compress — mirrors ``vesma_compress``."""

    text: str
    profile: str | None = None
    project: str = ""
    # A2 (ArchCom 2026-08-27) — issuer ledger: caller identity recorded
    # on the cache row for strict marker provenance.
    agent: str | None = None
    session: str | None = None


class RetrieveRequest(BaseModel):
    """Request body for POST /retrieve — mirrors ``vesma_retrieve``."""

    hash: str
    query: str | None = None
    snippet_count: int | None = None
    # ADR-0018 P1-a: optional project scopes the cache lookup — a hash
    # cached under another project is reported as not found.
    project: str | None = None
    # A2 (ArchCom 2026-08-27) — strict marker validation: marker metadata
    # (N from the marker) + caller identity (agent/session). Any of these
    # present makes the request marker-shaped; with validation on, a
    # failed check refuses the issuance (no content).
    validate_marker: bool | None = None
    original_chars: int | None = None
    agent: str | None = None
    session: str | None = None


@app.post("/compress")
async def compress_content(req: CompressRequest) -> dict[str, Any]:
    """Compress ``text`` via CCR and cache the original.

    Mirrors the ``vesma_compress`` MCP tool. Returns the CCR result dict
    (compressed text, hash, sizes, reduction, marker, …). Optional
    ``agent``/``session`` record the caller as the cache entry issuer
    (A2 marker provenance).
    """
    _track_http_call()
    mgr = get_manager()
    return mgr.compress_content(
        req.text,
        profile=req.profile,
        project=req.project,
        agent=req.agent,
        session=req.session,
    )


@app.post("/retrieve")
async def retrieve_content(req: RetrieveRequest) -> dict[str, Any]:
    """Retrieve a CCR-cached original (or FTS5 snippets when ``query`` is set).

    Mirrors the ``vesma_retrieve`` MCP tool. Issued content is scanned for
    secrets (ADR-0018 P0): matched spans are redacted in the response
    (``redactions`` counts them; ``redacted_patterns`` gives per-pattern
    counts); the stored original is never mutated. An optional ``project``
    scopes the lookup to that project's entries (ADR-0018 P1-a). A2 strict
    marker validation: ``validate_marker`` (or the ``ccr.validate_markers``
    knob) gates marker-shaped requests (``original_chars``/``agent``/
    ``session`` present) on existence + integrity + issuer provenance —
    a failed check returns ``refused=True`` with no content.
    """
    _track_http_call()
    mgr = get_manager()
    return mgr.retrieve_content(
        req.hash,
        query=req.query,
        snippet_count=req.snippet_count,
        project=req.project,
        validate_marker=req.validate_marker,
        original_chars=req.original_chars,
        agent=req.agent,
        session=req.session,
    )


# ── Auto-collect signal vector ─────────────────────────────────────────────────


@app.get("/auto-collect")
async def auto_collect_status() -> dict[str, Any]:
    """Compaction signal vector — mirrors ``vesma_auto_collect_status``.

    Returns the in-process call counter / elapsed-time signals plus
    client-populated heuristic slots. The ``recommendation`` field is
    ``"save_checkpoint"`` when either signal exceeds its threshold, else
    ``"ok"``.
    """
    with _auto_collect_lock:
        calls = _auto_collect_tracker["calls_since_save"]
        elapsed = (
            time.monotonic() - _auto_collect_tracker["last_save_ts"]
            if _auto_collect_tracker["last_save_ts"]
            else 0.0
        )
    call_threshold = _http_remind_calls()
    secs_threshold = _http_remind_secs()
    call_triggered = calls >= call_threshold
    elapsed_triggered = elapsed > secs_threshold and calls > 0
    return {
        "auto_collect_enabled": _auto_collect_state["enabled"],
        "signals": {
            "call_counter": {
                "calls_since_save": calls,
                "threshold": call_threshold,
                "triggered": call_triggered,
            },
            "elapsed_secs": {
                "value": int(elapsed),
                "threshold": secs_threshold,
                "triggered": elapsed_triggered,
            },
            "context_size_heuristic": {"value": None, "note": "populated by client"},
            "summary_marker_detected": {"value": None, "note": "populated by client"},
            "reference_drop_heuristic": {"value": None, "note": "populated by client"},
        },
        "recommendation": ("save_checkpoint" if (call_triggered or elapsed_triggered) else "ok"),
        "next_reminder_in_calls": max(0, call_threshold - calls),
    }


# ── URL ingest ─────────────────────────────────────────────────────────────────


class IngestUrlRequest(BaseModel):
    """Request body for POST /ingest-url — mirrors ``vesma_ingest_url``."""

    url: str
    tags: list[str]


@app.post("/ingest-url", status_code=201)
async def ingest_url(req: IngestUrlRequest) -> dict[str, Any]:
    """Fetch a web page, extract main text, and save it as a RAW memory.

    Mirrors the ``vesma_ingest_url`` MCP tool. Credentials embedded in the
    URL are stripped before storage (OWASP A02). Tags are validated through
    the project's tag contract.
    """
    _track_http_call()
    mgr = get_manager()
    settings = mgr.settings
    url_clean = re.sub(r"(https?://)([^@]*@)", r"\1", req.url)
    try:
        tags = validate_tag_contract(req.tags, strict=settings.vesma.strict_tag_contract)
    except ValueError as exc:
        # ``TagContractError`` (a ``ValueError``) is a client error, not a
        # server fault — same mapping discipline as ``create_memory``.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    project = next((t[len("project:") :] for t in tags if t.startswith("project:")), "")
    # P1 repair (review round): the len("agent") slice dropped the ':'
    # and stored ':a' in the denormalised column for tag agent:a —
    # agent_recall then missed the row. REST twin of the MCP slice.
    agent = next((t[len("agent:") :] for t in tags if t.startswith("agent:")), "")
    memory = mgr.ingest_url(url_clean, tags=tags, project=project, agent=agent)
    return {"id": str(memory.id), "title": memory.auto_title(), "url": url_clean}


# ── Document ingest (ADR-0027 Phase 3, epic #308) ─────────────────────────────


class IngestDocumentRequest(BaseModel):
    """Request body for POST /ingest-document — mirrors ``vesma_ingest_document``.

    ADR-0027 invariant 8: the ingested document is UNTRUSTED CONTENT.
    The chunks are born quarantined (excluded from every issuance path)
    and released per-chunk by the ADR-0019 Phase A danger sweep at
    ingest-completion. A re-ingest of the same ``doc_id`` replaces the
    chunks and bumps the doc-chunk cache version in the same
    transaction (invariant 4).
    """

    text: str
    doc_id: str
    tags: list[str]
    title: str | None = None
    source_url: str | None = None


@app.post("/ingest-document", status_code=201)
async def ingest_document(req: IngestDocumentRequest) -> dict[str, Any]:
    """Ingest a document as chunked, born-quarantined memory rows (F3).

    Mirrors the ``vesma_ingest_document`` MCP tool. Chunks are born
    quarantined (ADR-0027 invariant 8) and swept at completion; a
    re-ingest of the same ``doc_id`` replaces the rows and bumps the
    ccr_cache doc-chunk version in the same transaction (invariant 4).
    ``POST /ingest-url`` keeps its single-row pre-F3 semantics — that
    boundary is deliberate (the existing tool is not retroactively
    quarantined).
    """
    _track_http_call()
    mgr = get_manager()
    settings = mgr.settings
    doc_id = req.doc_id.strip()
    if not doc_id:
        raise HTTPException(status_code=422, detail="doc_id must be a non-empty string")
    try:
        tags = validate_tag_contract(req.tags, strict=settings.vesma.strict_tag_contract)
    except ValueError as exc:
        # ``TagContractError`` (a ``ValueError``) is a client error, not a
        # server fault — same mapping discipline as ``create_memory``.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    project = next((t[len("project:") :] for t in tags if t.startswith("project:")), "")
    agent = next((t[len("agent:") :] for t in tags if t.startswith("agent:")), "")
    result = mgr.ingest_document(
        req.text,
        doc_id=doc_id,
        title=req.title,
        tags=tags,
        project=project,
        agent=agent,
        source_url=req.source_url,
    )
    return {
        "doc_id": result.doc_id,
        "chunks_total": result.chunks_total,
        "released": result.released,
        "quarantined": result.quarantined,
        "chunk_ids": list(result.memory_ids),
        "reingest": result.reingest,
        "cache_version": result.cache_version,
        "truncated": result.truncated,
    }


# ── File watcher (project-graph poll, ADR-0032 §3.2) ─────────────────────────


class WatchStartRequest(BaseModel):
    """Request body for POST /watch/start — mirrors ``vesma_watch_start``."""

    project_id: str
    agent: str
    session: str | None = None


@app.post("/watch/start")
async def watch_start(req: WatchStartRequest) -> dict[str, Any]:
    """Register a project's code graph for the in-process watch poll.

    Mirrors the ``vesma_watch_start`` MCP tool (ADR-0032 §3.2): checks the
    project's indexed files by mtime+size on an adaptive interval and
    reindexes on ACTUAL changes — audited with reason ``watch``. Requires the
    operator flags ``code_graph.enabled`` and ``code_graph.watch``; refuses
    without an existing index. The former directory-watcher form was an
    unimplemented stub and is gone.
    """
    _track_http_call()
    mgr = get_manager()
    return _graph_call(
        lambda: mgr.watch_start(req.project_id, agent=req.agent, session=req.session)
    )


@app.post("/watch/stop")
async def watch_stop(project_id: str | None = None) -> dict[str, Any]:
    """Stop one watch registration (by project_id) or ALL of them.

    Mirrors the ``vesma_watch_stop`` MCP tool. Idempotent.
    """
    _track_http_call()
    mgr = get_manager()
    stopped = mgr.watch_stop(project_id)
    return {"status": "stopped", **stopped}


@app.get("/watch/status")
async def watch_status() -> dict[str, Any]:
    """Return watch registrations and the last poll outcome per project.

    Mirrors the ``vesma_watch_status`` MCP tool; ``running`` stays
    top-level for existing consumers.
    """
    _track_http_call()
    mgr = get_manager()
    return mgr.watch_status()


# ── Export / Import (M17 — backup/restore) ────────────────────────────────────


class ExportRequest(BaseModel):
    """Request body for POST /api/v1/export."""

    format: str = "json"  # json | sqlite
    compress: str = "none"  # none | gzip | zstd
    encrypt: bool = False
    project: str | None = None
    agent: str | None = None
    status: str | None = None
    tags: list[str] | None = None
    since: str | None = None
    until: str | None = None


@app.post("/api/v1/export")
async def api_export(
    req: ExportRequest,
    request: Request,
    passphrase: str | None = Header(None, alias="X-Mnemos-Passphrase"),
) -> StreamingResponse:
    """Export memories and stream the resulting file as a download.

    Passphrase for encryption is read from the ``X-Mnemos-Passphrase``
    header (handled below) — kept out of the request body so it is not
    logged as a request parameter.

    Stage 1 delete (F2, cascade review): operator-aware surface. The
    ``sqlite`` format is the WHOLE database — tombstoned rows, the
    deletion journal, workflow locks — so it requires operator context
    (admitted session/token under ``auth_enabled=true``; loopback
    single-operator by default), 403 otherwise. The ``json`` format
    includes tombstoned rows only for an operator context; an
    agent-context caller gets the default-filtered payload.
    """
    operator = _operator_context(request)
    if req.format == "sqlite" and not operator:
        raise HTTPException(
            status_code=403,
            detail=(
                "format='sqlite' exports the full database (deleted memories "
                "+ deletion journal) and requires an operator session/token"
            ),
        )
    import io
    import json as _json

    from vesma.cli.export import (
        CompressMode,
        ExportFilter,
        ExportFormat,
        build_json_payload,
    )
    from vesma.models import MemoryStatus

    mgr = get_manager()

    try:
        fmt = ExportFormat(req.format)
        comp = CompressMode(req.compress)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    status_enum: MemoryStatus | None = None
    if req.status:
        try:
            status_enum = MemoryStatus(req.status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid status: {req.status}") from exc

    since_dt = _parse_iso(req.since)
    until_dt = _parse_iso(req.until)
    filt = ExportFilter(
        project=req.project,
        agent=req.agent,
        status=status_enum,
        # Input boundary (6.0.0): vesma:* aliases normalize to the stored
        # mnemos:* form before the export filter matches row tags.
        tags=normalize_tag_aliases(req.tags) if req.tags else req.tags,
        since=since_dt,
        until=until_dt,
        # Stage 1 delete (F2): tombstoned rows ship only to an operator
        # context (round-trip fidelity); agent contexts get the filtered
        # payload.
        include_tombstoned=operator,
    )

    if fmt == ExportFormat.JSON:
        payload = build_json_payload(mgr, filt)
        raw = _json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        media = "application/json"
        suffix = "json"
    else:
        from vesma.cli.export import _build_sqlite_snapshot

        raw = _build_sqlite_snapshot(mgr)
        media = "application/gzip"
        suffix = "tar.gz"

    # Compression
    from vesma.cli.export import _compress

    payload_bytes, _warnings = _compress(raw, comp)
    if comp == CompressMode.GZIP and fmt == ExportFormat.JSON:
        media = "application/gzip"
        suffix = "json.gz"

    # Encryption
    if req.encrypt:
        if not passphrase:
            raise HTTPException(
                status_code=400,
                detail="Encryption requested but X-Mnemos-Passphrase header is missing.",
            )
        from vesma.cli.export import _encrypt

        payload_bytes = _encrypt(payload_bytes, passphrase)
        media = "application/octet-stream"
        suffix = "enc"

    filename = f"vesma-export.{suffix}"
    return StreamingResponse(
        io.BytesIO(payload_bytes),
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO-8601 date string, returning None on None/empty."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid ISO date: {value}") from exc


@app.post("/api/v1/import")
async def api_import(
    file: UploadFile = File(...),  # noqa: B008 — FastAPI idiom for multipart upload
    mode: str = Query(default="merge"),
    overwrite: bool = Query(default=False),
    confirm: bool = Query(default=False),
    dry_run: bool = Query(default=False),
    passphrase: str | None = Header(None, alias="X-Mnemos-Passphrase"),
) -> dict[str, Any]:
    """Import an export file uploaded as multipart form data.

    Returns a summary dict with ``imported``, ``skipped``, ``updated``,
    ``errors``, and ``warnings``. Encryption passphrase is read from the
    ``X-Mnemos-Passphrase`` header (kept out of the body / logs).
    """
    from vesma.cli.import_ import run_import

    mgr = get_manager()

    # Stream the upload into a temp file so run_import can read it.
    import tempfile

    with tempfile.NamedTemporaryFile(delete=False, suffix=f"-{file.filename or 'import'}") as tf:
        tf.write(await file.read())
        tmp_path = Path(tf.name)
    try:
        result = run_import(
            mgr,
            tmp_path,
            mode=mode,
            overwrite=overwrite,
            confirm=confirm,
            dry_run=dry_run,
            passphrase=passphrase,
        )
        return result.summary()
    finally:
        tmp_path.unlink(missing_ok=True)


# ── Project graph API (ADR-0032 §3.3 — REST twins of the 10 MCP tools) ───────
# Surface parity canon: every vesma_<tool> has a /graph/ twin riding the
# SAME app, so the ADR-0014 auth contour (AuthMiddleware) applies unchanged.
# The policy layers (PG2 confinement, token contract, PG3/PG4/PG7) live in
# CodeGraphService — these routes are thin adapters, as the MCP handlers are.


class GraphIndexRequest(BaseModel):
    project_id: str
    agent: str
    session: str | None = None
    incremental: bool = True
    reason: str | None = None


class GraphSearchRequest(BaseModel):
    project_id: str
    query: str
    agent: str
    session: str | None = None
    kind: str | None = None
    limit: int = 50
    cursor: int = 0
    max_output_tokens: int | None = None
    include_signature: bool = False
    walk_cursor: int = 0


class GraphTraceRequest(BaseModel):
    project_id: str
    qname: str
    agent: str
    session: str | None = None
    depth: int = 2
    max_output_tokens: int | None = None


class GraphOutlineRequest(BaseModel):
    project_id: str
    path: str
    agent: str
    session: str | None = None
    cursor: int = 0
    max_output_tokens: int | None = None


class GraphSnippetRequest(BaseModel):
    project_id: str
    path: str
    start_line: int
    end_line: int
    agent: str
    session: str | None = None
    max_output_tokens: int | None = None


class GraphCoverageRequest(BaseModel):
    project_id: str
    paths: list[str]
    agent: str
    session: str | None = None


class GraphDeleteRequest(BaseModel):
    agent: str
    session: str | None = None
    reason: str | None = None
    confirm: bool = False
    confirm_name: str | None = None


def _graph_error_status(exc: Exception) -> int:
    """Map service refusals to HTTP codes: disabled → 503 (operator gate),
    confinement → 403 (policy), limit breach → 413, everything else the
    caller caused → 400."""
    from vesma.codegraph.indexer import IndexLimitError
    from vesma.codegraph.service import (
        GraphBudgetError,
        GraphConfinementError,
        GraphDisabledError,
    )

    if isinstance(exc, GraphDisabledError):
        return 503
    if isinstance(exc, GraphConfinementError):
        return 403
    if isinstance(exc, IndexLimitError):
        return 413
    if isinstance(exc, GraphBudgetError):
        return 400
    return 400


def _graph_call(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run one graph operation, mapping service refusals to HTTP errors."""
    from vesma.codegraph.indexer import IndexLimitError
    from vesma.codegraph.service import GraphToolError

    try:
        return fn()
    except GraphToolError as exc:
        raise HTTPException(status_code=_graph_error_status(exc), detail=str(exc)) from exc
    except IndexLimitError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc


def _graph_service() -> Any:
    from vesma.codegraph.service import get_graph_service

    return get_graph_service(get_manager())


@app.post("/graph/index")
async def graph_index(req: GraphIndexRequest) -> dict[str, Any]:
    """Twin of vesma_index_project."""
    return _graph_call(
        lambda: _graph_service().index_project(
            req.project_id,
            agent=req.agent,
            session=req.session,
            incremental=req.incremental,
            reason=req.reason,
        )
    )


@app.get("/graph/status/{project_id}")
async def graph_status(project_id: str, agent: str, session: str | None = None) -> dict[str, Any]:
    """Twin of vesma_project_graph_status."""
    return _graph_call(lambda: _graph_service().status(project_id, agent=agent, session=session))


@app.post("/graph/search")
async def graph_search(req: GraphSearchRequest) -> dict[str, Any]:
    """Twin of vesma_search_graph."""
    return _graph_call(
        lambda: _graph_service().search_graph(
            req.project_id,
            req.query,
            agent=req.agent,
            session=req.session,
            kind=req.kind,
            limit=req.limit,
            cursor=req.cursor,
            max_output_tokens=req.max_output_tokens,
            include_signature=req.include_signature,
            walk_cursor=req.walk_cursor,
        )
    )


@app.post("/graph/trace")
async def graph_trace(req: GraphTraceRequest) -> dict[str, Any]:
    """Twin of vesma_trace_path."""
    return _graph_call(
        lambda: _graph_service().trace_path(
            req.project_id,
            req.qname,
            agent=req.agent,
            session=req.session,
            depth=req.depth,
            max_output_tokens=req.max_output_tokens,
        )
    )


@app.post("/graph/outline")
async def graph_outline(req: GraphOutlineRequest) -> dict[str, Any]:
    """Twin of vesma_get_file_outline."""
    return _graph_call(
        lambda: _graph_service().get_file_outline(
            req.project_id,
            req.path,
            agent=req.agent,
            session=req.session,
            cursor=req.cursor,
            max_output_tokens=req.max_output_tokens,
        )
    )


@app.post("/graph/snippet")
async def graph_snippet(req: GraphSnippetRequest) -> dict[str, Any]:
    """Twin of vesma_get_code_snippet."""
    return _graph_call(
        lambda: _graph_service().get_code_snippet(
            req.project_id,
            req.path,
            req.start_line,
            req.end_line,
            agent=req.agent,
            session=req.session,
            max_output_tokens=req.max_output_tokens,
        )
    )


@app.post("/graph/coverage")
async def graph_coverage(req: GraphCoverageRequest) -> dict[str, Any]:
    """Twin of vesma_check_graph_coverage."""
    return _graph_call(
        lambda: _graph_service().check_coverage(
            req.project_id, req.paths, agent=req.agent, session=req.session
        )
    )


@app.get("/graph/schema")
async def graph_schema(
    agent: str, project_id: str | None = None, session: str | None = None
) -> dict[str, Any]:
    """Twin of vesma_get_graph_schema."""
    return _graph_call(
        lambda: _graph_service().get_graph_schema(project_id, agent=agent, session=session)
    )


@app.get("/graph/projects")
async def graph_projects(agent: str, session: str | None = None) -> dict[str, Any]:
    """Twin of vesma_list_graph_projects."""
    return _graph_call(lambda: _graph_service().list_graph_projects(agent=agent, session=session))


@app.delete("/graph/projects/{project_id}")
async def graph_delete_project(project_id: str, req: GraphDeleteRequest) -> dict[str, Any]:
    """Twin of vesma_delete_graph_project (index purge; a GHOST
    registration — root missing on disk — is removed entirely behind
    the confirm + confirm_name evidence gate)."""
    return _graph_call(
        lambda: _graph_service().delete_graph_project(
            project_id,
            agent=req.agent,
            session=req.session,
            reason=req.reason,
            confirm=req.confirm,
            confirm_name=req.confirm_name,
        )
    )


class GraphRegisterRequest(BaseModel):
    """Request body for POST /api/v1/graph/register — mirrors ``vesma_register_project``."""

    project_id: str
    root: str
    agent: str
    session: str | None = None


class GraphRepointRequest(BaseModel):
    """Request body for POST /api/v1/graph/repoint — mirrors the ``vesma graph repoint`` CLI."""

    project_id: str
    new_root: str
    agent: str
    session: str | None = None
    reason: str | None = None


@app.post("/api/v1/graph/register")
async def graph_register(req: GraphRegisterRequest) -> dict[str, Any]:
    """Register a project root for the code graph — twin of
    ``vesma_register_project`` (#454; the agent-facing answer to
    «graph tools answer not registered»).

    Agent-scoped like the MCP tool: ``source="agent"``, so the operator
    gate ``code_graph.agent_registration`` applies (refusal → 403 with
    the actionable message). The operator path (never gated) remains the
    ``vesma graph register`` CLI. Idempotent when the root is already
    registered; confinement refusals (missing dir, no manifest marker,
    ``$HOME``/fs-root, name collision on another root) → 403, audited.
    """
    return _graph_call(
        lambda: _graph_service().register_project(
            req.project_id,
            req.root,
            agent=req.agent,
            session=req.session,
        )
    )


@app.post("/api/v1/graph/repoint")
async def graph_repoint(req: GraphRepointRequest) -> dict[str, Any]:
    """Re-point a GHOST registration at its moved root — twin of the
    ``vesma graph repoint`` CLI (#450).

    Ghost recovery only: when the OLD root still exists on disk the
    repoint is refused (403 — move-root is not repoint). The stale index
    is purged (derived data) and rebuilt by the next
    ``POST /graph/index``; the epoch bumps so consumers see the new
    generation. One root = one graph: a new root already claimed by
    another project is a loud 403.
    """
    return _graph_call(
        lambda: _graph_service().repoint_project(
            req.project_id,
            req.new_root,
            agent=req.agent,
            session=req.session,
            reason=req.reason,
        )
    )


# ── A2A Sessions API (M16) ──────────────────────────────────────────────────
# Mounted under ``/v1`` so the existing ``/memories``, ``/recall/*`` and
# ``/search`` routes are untouched.  The router reads its
# ``SessionStore`` from ``app.state.sessions_store`` (set in ``lifespan``)
# and falls back to a default ``load_settings()`` store when called
# outside the standard app (e.g. in a unit test that builds its own
# TestClient).
app.include_router(sessions_router, prefix="/v1")

# ── Auth API (T-AUTH, ADR-0014) ───────────────────────────────────────────────
app.include_router(auth_router)

# ── Federation API (Phase 2 mediated pull, contract §3.2) ────────────────────
# The federation router registers ``POST /api/v1/federation/pull`` — the
# B-side endpoint for the A→B mediated pull flow. It is a thin adapter over
# :func:`vesma.federation_server.handle_pull`; auth is per-peer bearer
# (ADR-0016). The router reads its MemoryManager / Settings / AccessLog
# from ``app.state`` (set by lifespan) or falls back to the module singletons.
app.include_router(federation_router)

# Apply CORS middleware based on current settings.
# Middleware must be registered before the first request (i.e., here at module
# load time).  Starlette raises RuntimeError if add_middleware is called after
# the app has started, so this CANNOT be moved into ``lifespan``.  Tests that
# need custom CORS settings must call _setup_cors(test_app, settings) on their
# own test_app before TestClient.
#
# MERGE CONTRACT with feat/api-auth (AuthMiddleware): Starlette applies
# middleware in REVERSE order of registration (last added = outermost).  CORS
# MUST be the outermost layer so that pre-flight ``OPTIONS`` requests are
# answered before AuthMiddleware can reject them as unauthenticated.
# ``app.add_middleware(AuthMiddleware)`` is registered earlier (just after app
# construction); this call stays at the bottom so CORS wraps it as outermost.
_setup_cors(app, load_settings())
