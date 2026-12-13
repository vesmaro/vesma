"""The probe runner — one HealthReport per invocation (wave 5a3651de).

Contract (brief-pinned signature)::

    run_probes(settings, *, probe_ids=None, timeout_s=None) -> HealthReport

* respects the config toggles: ``health_check.enabled`` gates the whole
  surface, ``health_check.probes`` (per-probe ``{id: bool}``) drops
  individual probes from a FULL-registry run (a toggled-off probe is
  ABSENT — it did not run; it is not a SKIP). An EXPLICITLY requested
  probe (``--probe id``) removed by a toggle stays in the report as an
  honest SKIP row ("disabled by health_check.probes toggle") — the
  operator asked for it and it did not run; silence would read as
  "all probes passed";
* every probe is bounded by ``timeout_s`` (explicit override wins,
  else ``health_check.timeout_s``): a probe that exceeds the bound
  becomes a FAIL result ("timed out") — the in-process work itself
  cannot be killed, so the bound is best-effort-by-abandonment, which
  is exactly what the doctor's own 2s control-socket probes do. Honest
  limit: an in-flight hung probe thread may still delay PROCESS exit —
  ``concurrent.futures`` joins non-daemon workers at interpreter
  shutdown, even after the verdict returned;
* catches EVERY probe exception → FAIL result with a short, secret-free
  detail (never raises out);
* builds its own manager over ``settings`` (one per run, closed in
  ``finally``) — the CLI's singleton is not touched, so a health run
  never caches a foreign config into the CLI manager.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from vesma.health.protocol import HealthReport, ProbeResult, ProbeStatus
from vesma.health.registry import PROBE_FUNCS, PROBES

if TYPE_CHECKING:
    from vesma.config import Settings
    from vesma.manager import MemoryManager

__all__ = ["run_probes"]

logger = logging.getLogger(__name__)


def _manager_for(settings: Settings) -> MemoryManager:
    """Build the run's manager (seam for tests — patched to inject fakes)."""
    from vesma.manager import MemoryManager

    return MemoryManager(settings)


def _run_one(
    probe_id: str,
    mgr: MemoryManager,
    *,
    timeout_s: float,
    project_tag: str,
    deep: bool,
) -> ProbeResult:
    """Run ONE probe, converting every outcome into a ProbeResult.

    Exception → FAIL (short detail, exception type named — messages can
    carry config paths, never secret material); timeout → FAIL; the
    probe's own SKIP/OK/WARN/FAIL verdicts pass through.
    """
    spec = next(s for s in PROBES if s.id == probe_id)
    func = PROBE_FUNCS[probe_id]
    t0 = time.monotonic()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"health-{probe_id}")
    future = executor.submit(func, mgr, timeout_s=timeout_s, project_tag=project_tag, deep=deep)
    try:
        result = future.result(timeout=timeout_s)
    except FuturesTimeoutError:
        logger.warning("health probe %s exceeded the %.1fs timeout", probe_id, timeout_s)
        return ProbeResult(
            probe_id=probe_id,
            surface=spec.surface,
            status=ProbeStatus.FAIL,
            latency_ms=round((time.monotonic() - t0) * 1000, 2),
            metrics={},
            detail=f"timed out after {timeout_s:.1f}s (bound is "
            "abandonment — the probe thread may still finish in the "
            "background, and a hung probe may delay process exit at "
            "interpreter shutdown)",
        )
    except Exception as exc:
        logger.warning("health probe %s raised: %s", probe_id, exc, exc_info=True)
        # Bound and sanitize at the SOURCE (the trends-store idiom):
        # control characters become spaces and the detail stays under
        # the sink's 256-char gate — an over-long crash row would be
        # silently dropped from trends history. The exception TYPE name
        # leads the string and always survives the bound; the message
        # may carry config paths, never secret material.
        crash = f"probe crashed: {type(exc).__name__}: {exc}"
        detail = "".join(c if c.isprintable() else " " for c in crash)[:200]
        return ProbeResult(
            probe_id=probe_id,
            surface=spec.surface,
            status=ProbeStatus.FAIL,
            latency_ms=round((time.monotonic() - t0) * 1000, 2),
            metrics={},
            detail=detail,
        )
    finally:
        # Do NOT join a hung probe thread (shutdown(wait=False)): the
        # timeout verdict must return promptly; a still-running probe
        # finishes (or leaks with the process) in the background.
        # cancel_futures: probes QUEUED but not started must not run
        # after the verdict was already answered.
        executor.shutdown(wait=False, cancel_futures=True)
    return result


def run_probes(
    settings: Settings,
    *,
    probe_ids: list[str] | None = None,
    timeout_s: float | None = None,
    project_tag: str | None = None,
    deep: bool = False,
    _manager: MemoryManager | None = None,
) -> HealthReport:
    """Run the probe registry and return the report (never raises).

    Args:
        settings: Resolved settings (``health_check`` section governs).
        probe_ids: Explicit subset to run (registry order preserved);
            ``None`` = every non-toggled-off probe. A requested id
            removed by a ``health_check.probes`` toggle stays in the
            report as an honest SKIP row (never silent). Unknown ids
            are the CALLER's validation duty (the CLI refuses them with
            exit 2; the config validator refuses them at load time).
        timeout_s: Per-probe bound; ``None`` = ``health_check.timeout_s``.
        project_tag: Project slug for the probes that tag their rows;
            ``None`` = ``health_check.snapshot_project``.
        deep: Enable the heavier optional probe variants (off by
            default — the ``--deep`` flag).
        _manager: Test seam — run against this manager instead of
            building one (closed only when we built it ourselves).

    Returns:
        The :class:`HealthReport` (registry-ordered results, summary
        counts, ISO-8601 UTC ``started_at``).
    """
    cfg = settings.health_check
    if not cfg.enabled:
        # The whole surface is switched off in this installation: an
        # empty report, honestly labelled — callers (the CLI) refuse
        # with a usage error before reaching here.
        return HealthReport(
            started_at=datetime.now(UTC).isoformat(),
            duration_ms=0.0,
            results=(),
        )

    effective_timeout = float(timeout_s) if timeout_s is not None else cfg.timeout_s
    effective_project = project_tag if project_tag is not None else cfg.snapshot_project

    # Toggle resolution: explicit subset ∩ per-probe config toggles,
    # keeping registry order. A toggled-off probe NEVER runs; the
    # difference is the report shape — an EXPLICITLY requested probe
    # removed by a toggle stays in the run as an honest SKIP row, while
    # in a full-registry run it is simply absent.
    explicit_subset = probe_ids is not None
    wanted = list(PROBE_FUNCS) if probe_ids is None else list(probe_ids)
    ordered = [spec.id for spec in PROBES if spec.id in set(wanted)]
    toggled_off = frozenset(pid for pid in ordered if not cfg.probes.get(pid, True))
    runnable = [pid for pid in ordered if pid not in toggled_off]
    # The ids the report iterates: explicit subsets keep the toggled-off
    # entries (rendered as SKIP below); full-registry runs drop them.
    run_ids = ordered if explicit_subset else runnable

    started_at = datetime.now(UTC).isoformat()
    t0 = time.monotonic()
    results: list[ProbeResult] = []
    # The manager exists only when at least one probe will actually run
    # (an all-disabled explicit selection answers from the registry
    # alone); a caller-provided _manager is never closed by us.
    own_manager = _manager is None and bool(runnable)
    mgr: MemoryManager | None = _manager
    if own_manager:
        mgr = _manager_for(settings)
    try:
        for probe_id in run_ids:
            if probe_id in toggled_off:
                spec = next(s for s in PROBES if s.id == probe_id)
                results.append(
                    ProbeResult(
                        probe_id=probe_id,
                        surface=spec.surface,
                        status=ProbeStatus.SKIP,
                        latency_ms=0.0,
                        metrics={},
                        detail="disabled by health_check.probes toggle",
                    )
                )
                continue
            assert mgr is not None  # nosec B101 - runnable non-empty guarantees a manager (invariant, not validation)
            results.append(
                _run_one(
                    probe_id,
                    mgr,
                    timeout_s=effective_timeout,
                    project_tag=effective_project,
                    deep=deep,
                )
            )
    finally:
        if own_manager and mgr is not None:
            try:
                mgr.close()
            except Exception:  # closing a broken manager must not mask the report
                logger.debug("health run manager close failed", exc_info=True)
    return HealthReport(
        started_at=started_at,
        duration_ms=round((time.monotonic() - t0) * 1000, 2),
        results=tuple(results),
    )
