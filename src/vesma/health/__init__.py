"""``vesma.health`` — systematic health-check probes over vesma surfaces.

Wave 5a3651de, Leg A: the shared types (:mod:`vesma.health.protocol`),
the 7-probe registry (:mod:`vesma.health.registry`), the probe
implementations (:mod:`vesma.health.probes`), the runner
(:mod:`vesma.health.runner`), the renderers (:mod:`vesma.health.report`)
and the memory snapshot (:mod:`vesma.health.snapshot`).

Leg B adds ``store`` (history accumulation into the metrics sidecar)
and ``trends`` (static-HTML rendering) — the CLI ``trends`` subcommand
belongs to that leg.
"""

from __future__ import annotations

# Importing the probes module wires PROBE_FUNCS (the implementations
# register themselves into the registry map at import time).
from vesma.health import probes as _probes  # noqa: F401 — registration side effect
from vesma.health.protocol import HealthReport, ProbeResult, ProbeStatus
from vesma.health.registry import (
    PROBE_FUNCS,
    PROBE_IDS,
    PROBES,
    ProbeSpec,
    get_probe_spec,
    validate_probe_ids,
)
from vesma.health.report import (
    HEALTH_SCHEMA_VERSION,
    render_json,
    render_text,
    report_exit_code,
)
from vesma.health.runner import run_probes
from vesma.health.snapshot import SNAPSHOT_TAG, write_snapshot

__all__ = [
    "HEALTH_SCHEMA_VERSION",
    "PROBES",
    "PROBE_FUNCS",
    "PROBE_IDS",
    "SNAPSHOT_TAG",
    "HealthReport",
    "ProbeResult",
    "ProbeSpec",
    "ProbeStatus",
    "get_probe_spec",
    "render_json",
    "render_text",
    "report_exit_code",
    "run_probes",
    "validate_probe_ids",
    "write_snapshot",
]
