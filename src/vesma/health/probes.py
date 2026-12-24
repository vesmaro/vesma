"""The seven probe implementations (wave 5a3651de, Leg A).

Every probe:

* is IN-PROCESS over the manager/sdk — no network MCP calls;
* returns SKIP (never FAIL) when its surface is not configured/enabled
  in this installation, FAIL only when configured but broken;
* measures its own wall-clock latency (the runner adds the outer
  timeout bound);
* carries a small bounded JSON-safe ``metrics`` dict and a one-line
  secret-free ``detail`` — probe rows/cards never contain secret
  material (all probe payloads are synthetic, nonces included).

Contract exceptions a probe may raise are converted to FAIL results by
the runner — probes do not swallow unexpected errors themselves (the
one deliberate exception: ``recall_recency``, which the brief pins as
"never FAILs", maps its own internal errors to SKIP with an honest
detail line).

Proven probe recipes come from session 63cc8061 (compress→retrieve
roundtrip + strict negatives, graph register/index live,
recall-recency).
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from vesma.health.protocol import ProbeResult, ProbeStatus
from vesma.health.registry import (
    GRAPH_FRESH_WARN_PCT,
    GRAPH_STATUS_DETAIL_CAP,
    PROBE_AGENT,
    PROBE_FUNCS,
    PROBE_RECALL_QUERY,
    ProbeSpec,
)

if TYPE_CHECKING:
    from vesma.manager import MemoryManager

__all__ = [
    "run_assemble_usage",
    "run_compress_retrieve",
    "run_graph_status",
    "run_hooks_wiring",
    "run_recall_recency",
    "run_store_roundtrip",
    "run_transport",
]


# ── result helper ─────────────────────────────────────────────────────────────


def _result(
    spec: ProbeSpec,
    status: ProbeStatus,
    t0: float,
    metrics: dict[str, int | float | str],
    detail: str,
) -> ProbeResult:
    """Build a ProbeResult with the measured latency (monotonic clock)."""
    return ProbeResult(
        probe_id=spec.id,
        surface=spec.surface,
        status=status,
        latency_ms=round((time.monotonic() - t0) * 1000, 2),
        metrics=metrics,
        detail=detail,
    )


def _spec(probe_id: str) -> ProbeSpec:
    """Registry spec for a probe function (fails loudly on drift)."""
    from vesma.health.registry import get_probe_spec

    found = get_probe_spec(probe_id)
    assert found is not None, (  # nosec B101 - invariant guard after the registry lookup, never user-reachable
        f"probe {probe_id} missing from PROBES registry"
    )
    return found


def _as_aware(dt: datetime) -> datetime:
    """Normalize a possibly tz-naive datetime to UTC-aware (assumed UTC).

    Naive stamps reach the health plane from legacy/import paths; the
    probe arithmetic (age, inversion scan) requires a common tzinfo.
    """
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


# ── 1. store_roundtrip (surface: memory) ──────────────────────────────────────


def run_store_roundtrip(
    mgr: MemoryManager, *, timeout_s: float, project_tag: str, deep: bool = False
) -> ProbeResult:
    """Add a probe row, find its nonce, delete it (leftover row = FAIL).

    The ONLY probe allowed to write to memory: the row carries the
    ``health-probe`` tag plus the configured project tag, is verified by
    a nonce search, and is deleted BY ID in ``finally`` — a row that
    survives the probe is a probe FAIL (the write surface is broken in
    the delete direction).
    """
    spec = _spec("store_roundtrip")
    t0 = time.monotonic()
    nonce = uuid.uuid4().hex[:16]
    content = (
        f"health-probe {nonce}: synthetic store roundtrip probe row "
        "(written and deleted by `vesma health check`; never contains "
        "operator data)"
    )
    tags = [
        f"project:{project_tag}",
        f"agent:{PROBE_AGENT}",
        "vesma:note",
        "health-probe",
    ]

    from vesma.models import MemoryCreate

    memory = mgr.add(
        MemoryCreate(content=content, title=f"health-probe {nonce}", tags=tags),
        project=project_tag,
        agent=PROBE_AGENT,
    )
    chars = len(content)
    found_ids: list[str] = []
    try:
        hits = mgr.search(
            nonce,
            limit=10 if deep else 5,
            include_raw=True,  # a fresh probe row is raw until the pipeline runs
        )
        found_ids = [h.memory.id for h in hits]
    finally:
        deleted = mgr.delete(memory.id)
    verified = memory.id in found_ids

    metrics: dict[str, int | float | str] = {
        "chars_written": chars,
        "hits": len(found_ids),
        "deleted": int(deleted),
    }
    if not deleted:
        # The leftover-row contract: a row we could not delete is a FAIL,
        # not a detail footnote — the probe promised zero writes.
        return _result(
            spec,
            ProbeStatus.FAIL,
            t0,
            metrics,
            f"probe row {memory.id} could NOT be deleted — leftover probe row "
            "(delete direction broken; inspect with `vesma delete <id>`)",
        )
    if not verified:
        return _result(
            spec,
            ProbeStatus.FAIL,
            t0,
            metrics,
            f"probe row {memory.id} written but the nonce search did not "
            "surface it (add→search roundtrip broken)",
        )
    return _result(
        spec,
        ProbeStatus.OK,
        t0,
        metrics,
        f"roundtrip ok (nonce {nonce[:8]}… written {chars} chars, found, deleted)",
    )


# ── 2. compress_retrieve (surface: ccr) ───────────────────────────────────────


def _synthetic_ccr_text(nonce: str, deep: bool) -> str:
    """Synthetic >= 500-char compressible text with a nonce inside.

    Plain structured log-like lines — zero secret material by
    construction (the CCR issuance secret-scan must answer clean).
    """
    lines = [
        f"2026-12-11T00:00:{i % 60:02d}Z INFO health-probe worker-{i % 4} "
        f"nonce={nonce} processed item {i}"
        for i in range(40 if deep else 20)
    ]
    lines.append(f"2026-12-11T00:01:00Z INFO health-probe done nonce={nonce}")
    return "\n".join(lines)


def run_compress_retrieve(
    mgr: MemoryManager, *, timeout_s: float, project_tag: str, deep: bool = False
) -> ProbeResult:
    """CCR roundtrip + the strict negatives (bogus hash, wrong issuer,
    hash-only refusal).

    The roundtrip leg is MARKER-SHAPED — it redeems the stamped row with
    its own ``(agent, session, original_chars)`` metadata, which is the
    A2 review F2 contract for strict deployments; the probe stays green
    at both values of ``ccr.validate_markers``.

    SKIP when ``ccr.enabled`` is false (the surface is not configured in
    this installation).
    """
    spec = _spec("compress_retrieve")
    t0 = time.monotonic()
    if not mgr.settings.ccr.enabled:
        return _result(
            spec, ProbeStatus.SKIP, t0, {}, "ccr.enabled=false — CCR surface not configured"
        )

    nonce = uuid.uuid4().hex[:16]
    text = _synthetic_ccr_text(nonce, deep)
    # >= ccr.min_size_chars so the compress actually engages (the default
    # floor is 500 chars; the synthetic text clears it — a floor raised
    # above the text size would make the probe lie, so verify the marker).
    compressed = mgr.compress_content(
        text, project=project_tag, agent=PROBE_AGENT, session=f"health-{nonce}"
    )
    marker_hash = str(compressed.get("hash", ""))
    if not marker_hash:
        return _result(
            spec,
            ProbeStatus.SKIP,
            t0,
            {"original_chars": len(text)},
            "compress returned no marker hash (text below ccr.min_size_chars "
            "or profile disabled) — nothing to verify",
        )

    strict = bool(mgr.settings.ccr.validate_markers)
    original_chars = int(compressed.get("original_size", len(text)))

    # Roundtrip: full-original retrieve must give the original back.
    # Marker-shaped on purpose (A2 review F2): strict deployments REFUSE
    # a hash-only retrieve of an issuer-stamped row — the gate is the
    # product, the probe used to be wrong. Redeeming with the metadata
    # the probe's own marker carries (PROBE_AGENT, health-<nonce>,
    # original size) makes the validation run on the probe's own issuer
    # context and pass; under lax mode the extra args are inert.
    retrieved = mgr.retrieve_content(
        marker_hash,
        project=project_tag,
        original_chars=original_chars,
        agent=PROBE_AGENT,
        session=f"health-{nonce}",
    )
    roundtrip_ok = bool(retrieved.get("found")) and retrieved.get("original") == text

    # Strict negative 1: a bogus hash must answer not-found.
    bogus = mgr.retrieve_content("f" * 64, project=project_tag)
    bogus_ok = not bogus.get("found", True)

    # Strict negative 2 (reachable in-process): wrong-issuer strict
    # validation must refuse — the row was minted by PROBE_AGENT, so a
    # different trusted-issuer context fails the provenance check.
    validation = mgr.validate_marker(
        marker_hash,
        project=project_tag,
        original_chars=original_chars,
        trusted_issuers={("not-the-probe-agent", None)},
    )
    refusal_ok = not validation.get("valid", True)

    # Strict negative 3 (A2 review F2 closure): under strict mode a
    # HASH-ONLY retrieve of the issuer-stamped row must come back
    # refused, with no content. With validate_markers=false the closure
    # is off by definition (hash-only redemption IS the configured
    # behavior), so the leg is skipped rather than asserted.
    if strict:
        hash_only = mgr.retrieve_content(marker_hash, project=project_tag)
        closure_ok = bool(hash_only.get("refused")) and not hash_only.get("original")
    else:
        closure_ok = True

    metrics: dict[str, int | float | str] = {
        "original_chars": original_chars,
        "compressed_chars": int(compressed.get("compressed_size", 0)),
        "reduction_pct": float(compressed.get("reduction_pct", 0.0)),
        "roundtrip_ok": int(roundtrip_ok),
        "negatives_ok": int(bogus_ok and refusal_ok and closure_ok),
        "hash_only_closure": (
            ("refused-ok" if strict else "skipped-lax") if closure_ok else "NOT-refused"
        ),
        "redactions": int(retrieved.get("redactions", 0)),
    }
    if not (roundtrip_ok and bogus_ok and refusal_ok and closure_ok):
        legs = [
            name
            for name, ok in (
                ("roundtrip", roundtrip_ok),
                ("bogus-hash", bogus_ok),
                ("wrong-issuer", refusal_ok),
                ("hash-only-closure", closure_ok),
            )
            if not ok
        ]
        return _result(spec, ProbeStatus.FAIL, t0, metrics, f"failed legs: {', '.join(legs)}")
    closure_note = (
        "hash-only closure refused" if strict else "hash-only leg n/a (validate_markers=false)"
    )
    return _result(
        spec,
        ProbeStatus.OK,
        t0,
        metrics,
        f"roundtrip ok, reduction {float(compressed.get('reduction_pct', 0.0)):.0f}%, "
        f"strict negatives hold (bogus hash, wrong-issuer); {closure_note}",
    )


# ── 3. assemble_usage (surface: context) ──────────────────────────────────────


def run_assemble_usage(
    mgr: MemoryManager, *, timeout_s: float, project_tag: str, deep: bool = False
) -> ProbeResult:
    """Assemble pipeline + metrics_id issuance + usage_report acceptance.

    Verifies the D1 usage loop end-to-end in-process: an assemble result
    gets a ``metrics_id`` from the vitals boundary and an empty-touched
    ``usage_report`` (the legitimate "used nothing" report) is accepted.

    SKIP when the vitals collection plane is not configured (``vitals.
    enabled=false`` → no metrics_id is ever issued — the plane this
    probe verifies is absent, not broken).
    """
    spec = _spec("assemble_usage")
    t0 = time.monotonic()
    if not mgr.settings.vitals.enabled:
        return _result(
            spec,
            ProbeStatus.SKIP,
            t0,
            {},
            "vitals.enabled=false — the assemble/usage metrics plane is "
            "not configured in this installation",
        )

    nonce = uuid.uuid4().hex[:12]
    result = mgr.assemble_context(
        session=f"health-{nonce}",
        project=project_tag,
        budget=2048 if deep else 512,
    )
    metrics_id = mgr.record_assemble_vitals(result)
    if metrics_id is None:
        return _result(
            spec,
            ProbeStatus.SKIP,
            t0,
            {},
            "assemble ran but the vitals boundary issued no metrics_id "
            "(collection plane unavailable) — usage loop not verifiable",
        )
    accepted = mgr.record_usage_vitals(int(metrics_id), block_ids_touched=[])

    stats = result.get("stats") or {}
    tokens = (stats.get("tokens") or {}) if isinstance(stats, dict) else {}
    metrics: dict[str, int | float | str] = {
        "blocks_included": len(result.get("blocks") or []),
        "estimated_tokens": int(tokens.get("estimated_tokens", 0) or 0),
        "stages_count": len(stats.get("stages") or []),
        "usage_row": int(accepted) if accepted is not None else -1,
    }
    if accepted is None:
        return _result(
            spec,
            ProbeStatus.FAIL,
            t0,
            metrics,
            f"metrics_id {metrics_id} issued but the empty-touched "
            "usage_report was NOT accepted (phase-C loop broken)",
        )
    return _result(
        spec,
        ProbeStatus.OK,
        t0,
        metrics,
        f"assemble ok ({metrics['blocks_included']} blocks, "
        f"{metrics['estimated_tokens']} est tokens); metrics_id {metrics_id} "
        "issued, empty usage_report accepted",
    )


# ── 4. graph_status (surface: code-graph) ─────────────────────────────────────


def run_graph_status(
    mgr: MemoryManager, *, timeout_s: float, project_tag: str, deep: bool = False
) -> ProbeResult:
    """Read-only registered-projects status (NO reindex, NO writes).

    WARN (never FAIL) on anomalies — missing roots, poisoned files,
    parse errors, stale indexes are operational facts the metrics carry;
    the service being DOWN or disabled is SKIP/FAIL territory:
    ``code_graph.enabled=false`` → SKIP; a service exception propagates
    to the runner (configured but broken → FAIL).
    """
    spec = _spec("graph_status")
    t0 = time.monotonic()
    if not mgr.settings.code_graph.enabled:
        return _result(
            spec,
            ProbeStatus.SKIP,
            t0,
            {},
            "code_graph.enabled=false — graph surface not configured",
        )
    from vesma.codegraph.service import GraphDisabledError, get_graph_service

    try:
        svc = get_graph_service(mgr)
    except GraphDisabledError as exc:
        return _result(spec, ProbeStatus.SKIP, t0, {}, f"graph service disabled: {exc}")

    listing = svc.list_graph_projects(agent=PROBE_AGENT)
    rows: list[dict[str, Any]] = listing.get("projects") or []
    registered = [r for r in rows if r.get("registered")]
    root_missing = sum(1 for r in registered if r.get("root_missing"))
    poisoned_total = sum(int(r.get("poisoned") or 0) for r in rows)

    # Per-project detail reads (parse errors + freshness), bounded.
    parse_errors = 0
    status_read_errors = 0
    fresh_samples: list[float] = []
    detailed = 0
    for row in registered:
        if detailed >= GRAPH_STATUS_DETAIL_CAP or not int(row.get("files") or 0):
            continue
        detailed += 1
        try:
            status = svc.status(str(row.get("project")), agent=PROBE_AGENT)
        except Exception:  # one unreadable project must not sink the probe
            status_read_errors += 1
            continue
        parse_errors += int(status.get("parse_error_count") or 0)
        staleness = status.get("staleness") or {}
        fresh = staleness.get("fresh_percent")
        if isinstance(fresh, (int, float)):
            fresh_samples.append(float(fresh))

    fresh_pct = round(sum(fresh_samples) / len(fresh_samples), 1) if fresh_samples else 100.0
    metrics: dict[str, int | float | str] = {
        "projects": len(registered),
        "root_missing": root_missing,
        "poisoned": poisoned_total,
        "parse_errors": parse_errors,
        "fresh_pct": fresh_pct,
        "status_read_errors": status_read_errors,
    }
    anomalies: list[str] = []
    if root_missing:
        anomalies.append(f"{root_missing} missing root(s)")
    if poisoned_total:
        anomalies.append(f"{poisoned_total} poisoned file(s)")
    if parse_errors:
        anomalies.append(f"{parse_errors} parse error(s)")
    if status_read_errors:
        anomalies.append(f"{status_read_errors} project status read(s) failed")
    if fresh_samples and fresh_pct < GRAPH_FRESH_WARN_PCT:
        anomalies.append(f"freshness {fresh_pct}% < {GRAPH_FRESH_WARN_PCT:.0f}%")
    if anomalies:
        return _result(spec, ProbeStatus.WARN, t0, metrics, "; ".join(anomalies) + " (see metrics)")
    return _result(
        spec,
        ProbeStatus.OK,
        t0,
        metrics,
        f"{len(registered)} registered project(s), roots intact, freshness {fresh_pct}%",
    )


# ── 5. recall_recency (surface: memory) ───────────────────────────────────────


def run_recall_recency(
    mgr: MemoryManager, *, timeout_s: float, project_tag: str, deep: bool = False
) -> ProbeResult:
    """Fixed-query recall + top-hit age; WARN only on staleness inversion.

    NEVER FAILs (the brief pins it): search is a read surface whose
    health is measured, not asserted — an internal error maps to SKIP
    with an honest detail. The staleness-inversion WARN fires only when
    a FRESHER matching row exists below an OLDER top-1 (ranking left
    freshness on the table).
    """
    spec = _spec("recall_recency")
    t0 = time.monotonic()
    try:
        hits = mgr.search(
            PROBE_RECALL_QUERY,
            limit=10 if deep else 5,
            include_raw=True,
        )
    except Exception as exc:
        return _result(
            spec,
            ProbeStatus.SKIP,
            t0,
            {},
            f"search failed (never-fail probe): {type(exc).__name__}: {exc}",
        )
    if not hits:
        return _result(
            spec,
            ProbeStatus.SKIP,
            t0,
            {},
            f"no rows match the probe query {PROBE_RECALL_QUERY!r} — "
            "empty store or query drifted out of the corpus",
        )
    now = datetime.now(UTC)
    # tz-naive created_at rows exist in the wild (import_.py falls back
    # to naive datetime.now()) — normalize BEFORE any arithmetic, or the
    # `now(UTC) - naive` subtraction raises TypeError and this
    # never-FAIL probe would FAIL.
    top_created = _as_aware(hits[0].memory.created_at)
    top_age_days = max((now - top_created).days, 0)
    inversion = [
        idx
        for idx, hit in enumerate(hits[1:], start=1)
        if _as_aware(hit.memory.created_at) > top_created
    ]
    metrics: dict[str, int | float | str] = {
        "top_age_days": top_age_days,
        "hits": len(hits),
        "inversions": len(inversion),
    }
    if inversion:
        return _result(
            spec,
            ProbeStatus.WARN,
            t0,
            metrics,
            f"staleness inversion: top hit is {top_age_days}d old but "
            f"{len(inversion)} fresher match(es) ranked below it "
            f"(first at rank {inversion[0] + 1})",
        )
    return _result(
        spec,
        ProbeStatus.OK,
        t0,
        metrics,
        f"top hit {top_age_days}d old, {len(hits)} hit(s), no staleness inversion",
    )


# ── 6. transport (surface: service) ───────────────────────────────────────────


def run_transport(
    mgr: MemoryManager, *, timeout_s: float, project_tag: str, deep: bool = False
) -> ProbeResult:
    """Local service reachability (API endpoint) with a short timeout.

    SKIP when no local vesma service is running (the supervisor does not
    answer) — a CLI-only installation has nothing to reach, which is
    "not configured", not broken. FAIL only when the service IS running
    but its configured API endpoint refuses connections.
    """
    spec = _spec("transport")
    t0 = time.monotonic()
    # The doctor's PUBLIC seam — the underscore predicate stays private
    # to the doctor's internals.
    from vesma.service.doctor_checks import supervisor_alive
    from vesma.service.health import TcpChecker

    alive = supervisor_alive()
    if not alive:
        return _result(
            spec,
            ProbeStatus.SKIP,
            t0,
            {"supervisor_alive": 0},
            "no local vesma service (supervisor not answering) — "
            "reachability not applicable on this installation",
        )

    api = mgr.settings.api
    probe_timeout = min(timeout_s, 2.0)
    checker = TcpChecker(api.host, api.port, probe_timeout)
    verdict = checker.check()
    metrics: dict[str, int | float | str] = {
        "supervisor_alive": 1,
        "endpoint_enabled": int(mgr.settings.mcp.endpoint_enabled),
        "api_port": api.port,
    }
    if not verdict.ok:
        return _result(
            spec,
            ProbeStatus.FAIL,
            t0,
            metrics,
            f"service supervisor is alive but the API endpoint "
            f"{api.host}:{api.port} is unreachable ({verdict.detail})",
        )
    return _result(
        spec,
        ProbeStatus.OK,
        t0,
        metrics,
        f"API endpoint {api.host}:{api.port} reachable "
        f"(mcp endpoint_enabled={bool(mgr.settings.mcp.endpoint_enabled)})",
    )


# ── 7. hooks_wiring (surface: hooks) ──────────────────────────────────────────


def run_hooks_wiring(
    mgr: MemoryManager, *, timeout_s: float, project_tag: str, deep: bool = False
) -> ProbeResult:
    """Informational hooks-config probe (OK/SKIP only, never FAILs).

    The hooks layer is stateless wrappers over existing manager paths —
    there is no master enable switch, so "configured" is always true
    while the config section exists. The probe reports the lifecycle
    hook count and the autocompression knob state; an import problem
    (a broken hooks module) maps to SKIP-with-detail, never FAIL.
    """
    spec = _spec("hooks_wiring")
    t0 = time.monotonic()
    try:
        # The import is the smoke check AND the metric source: the
        # lifecycle-hook truth is the hooks module's own action registry.
        import vesma.hooks as hooks_mod
    except Exception as exc:
        return _result(
            spec,
            ProbeStatus.SKIP,
            t0,
            {},
            f"hooks module not importable: {type(exc).__name__} (wiring "
            "informational only — see the doctor's MCP transport check)",
        )
    hooks = mgr.settings.hooks
    lifecycle_hooks = len(hooks_mod.HOOK_ACTIONS)
    metrics: dict[str, int | float | str] = {
        "lifecycle_hooks": lifecycle_hooks,
        "auto_compress": int(hooks.auto_compress),
        "max_output_chars": hooks.max_output_chars,
        "post_tool_call_deadline_ms": hooks.post_tool_call_deadline_ms,
        "min_output_chars": hooks.min_output_chars,
        "min_reduction_pct": hooks.min_reduction_pct,
    }
    return _result(
        spec,
        ProbeStatus.OK,
        t0,
        metrics,
        f"hooks config present ({lifecycle_hooks} lifecycle hooks); "
        f"auto_compress={'on' if hooks.auto_compress else 'off'}",
    )


# ── registry wiring ───────────────────────────────────────────────────────────

#: id → implementation. The registry-consistency test pins this map
#: against ``PROBES`` (every spec has exactly one implementation).
PROBE_FUNCS.update(
    {
        "store_roundtrip": run_store_roundtrip,
        "compress_retrieve": run_compress_retrieve,
        "assemble_usage": run_assemble_usage,
        "graph_status": run_graph_status,
        "recall_recency": run_recall_recency,
        "transport": run_transport,
        "hooks_wiring": run_hooks_wiring,
    }
)
