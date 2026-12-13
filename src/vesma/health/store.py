"""Health-check history plane — persist/load runs through the metrics sidecar.

Card 5a3651de, Leg B. The ONLY storage this plane touches is the existing
metrics sidecar (:class:`vesma.metrics.sink.MetricsStore`) via the additive
``health_check_runs`` table (born-final, see
:mod:`vesma.metrics.schema`) — no second database, the D-0002 discipline.

Module contract:

* :func:`new_run_id` — mint the correlation handle that groups one run's
  per-probe rows;
* :func:`persist_health_report` — one row per probe per run; per-row
  failures are non-fatal (the sink's refuse-and-log discipline) and never
  break the health check itself;
* :func:`load_history` — newest-first reader for the trends renderer and
  the CLI, degrading to an empty list when the sidecar is unavailable.

Parallel-leg discipline: ``vesma.health.protocol`` (the pinned
``ProbeResult``/``HealthReport`` shapes) is imported ONLY under
``TYPE_CHECKING`` — this module imports and runs standalone, without Leg
A's files on disk; at runtime the report objects arrive already built by
the runner and are consumed by their pinned attribute contract.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from vesma.metrics.sink import MetricsStore

if TYPE_CHECKING:
    # Leg A owns protocol.py; the pinned shapes live there. Runtime never
    # imports it — annotations are strings via `from __future__ import
    # annotations`, so this module hard-fails nowhere without Leg A.
    from vesma.health.protocol import HealthReport

__all__ = [
    "load_history",
    "new_run_id",
    "persist_health_report",
]


def new_run_id() -> str:
    """Mint a fresh run id — the correlation handle of one health run.

    Shape: ``hc-<UTC stamp>-<8 hex>`` — single-line, short (fits the
    sink's slug checks), unique-enough per run (random suffix), and
    human-sortable by its UTC stamp. The metrics sidecar is
    local-first by design, so collision resistance beyond the stamp is
    belt and braces, not a distributed guarantee.
    """
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"hc-{stamp}-{secrets.token_hex(4)}"


def persist_health_report(
    store: MetricsStore,
    report: HealthReport,
    *,
    run_id: str | None = None,
) -> str:
    """Persist every probe result of one health report. Returns the run id.

    One row per probe per run (the ``health_check_runs`` contract):
    ``run_id`` groups the rows, ``ts`` is stamped per row at write time
    (UTC epoch seconds, the sidecar convention — a run is persisted
    immediately after it finished, so row times sit within the run's
    tail). Individual row refusals (e.g. a drifted probe metric shape)
    are logged by the sink and skipped — the rest of the run's rows land
    honestly; this function raises only when ``report`` itself is not a
    structurally valid report, which is a programming error, not
    telemetry noise.
    """
    rid = run_id or new_run_id()
    for result in report.results:
        store.record_health_check_run(
            run_id=rid,
            probe_id=result.probe_id,
            surface=result.surface,
            status=str(result.status.value),
            latency_ms=float(result.latency_ms),
            detail=result.detail,
            metrics=dict(result.metrics),
        )
    return rid


def load_history(
    store: MetricsStore,
    *,
    limit: int = 200,
    probe_id: str | None = None,
) -> list[dict[str, Any]]:
    """Load recent probe rows, newest first — the trends/CLI reader.

    Thin passthrough over :meth:`MetricsStore.health_check_history`
    (rows: ``ts``/``run_id``/``probe_id``/``surface``/``status``/
    ``latency_ms``/``metrics``/``detail``); degrades to ``[]`` when the
    sidecar is unavailable.
    """
    return store.health_check_history(limit, probe_id=probe_id)
