"""The 7-probe registry — stable ids, surfaces and toggles (wave 5a3651de).

The registry is the JOIN KEY between:

* the config ``health_check.probes: {id: bool}`` per-probe toggles
  (:mod:`vesma.config` validates against :data:`PROBE_IDS` — an unknown
  id is a loud config error, never a silently-ignored toggle);
* the probe implementations in :mod:`vesma.health.probes`
  (:data:`PROBE_FUNCS`, keyed by the same ids);
* the history store and trends renderer (Leg B — ``probe_id`` column /
  per-probe sparklines).

Order matters: :data:`PROBES` is the run order (cheap, read-only probes
first; the one probe that writes and deletes its own row —
``store_roundtrip`` — runs first so a leftover row is attributable to a
single run).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vesma.health.protocol import ProbeResult

__all__ = [
    "PROBES",
    "PROBE_AGENT",
    "PROBE_FUNCS",
    "PROBE_IDS",
    "PROBE_RECALL_QUERY",
    "ProbeSpec",
    "get_probe_spec",
    "validate_probe_ids",
]


#: The headline-metric preference per probe, carried ON the registry
#: entry (single point of truth): both renderers (:mod:`vesma.health.report`
#: text table, :mod:`vesma.health.snapshot` card) consume
#: ``ProbeSpec.key_metrics`` — first PRESENT key wins, per probe result.
#: The metrics themselves stay owned by the probes; this is display
#: preference only.
_PROBE_KEY_METRICS: dict[str, tuple[str, ...]] = {
    "store_roundtrip": ("chars_written",),
    "compress_retrieve": ("reduction_pct",),
    "assemble_usage": ("blocks_included",),
    "graph_status": ("fresh_pct", "projects"),
    "recall_recency": ("top_age_days",),
    "transport": ("api_port",),
    "hooks_wiring": ("lifecycle_hooks",),
}


#: The audit/attribution agent slug every probe acts under (PG7-style
#: attribution for the graph reads; the ``agent:`` tag on the probe's own
#: memory row). A slug, not a secret.
PROBE_AGENT = "health-check"

#: The fixed recall-recency probe query. Deliberately stable: the probe
#: RECORDS the age of the top hit as a metric, so a moving query would
#: make the time series (Leg B trends) incomparable across runs.
PROBE_RECALL_QUERY = "checkpoint"

#: How many registered projects the graph_status probe inspects in
#: detail (per-project status read) before stopping — a bounded read.
GRAPH_STATUS_DETAIL_CAP = 5

#: Floor under which a project's ``fresh_percent`` counts as an anomaly
#: (graph_status WARN leg). Owned here so the trend (Leg B) and the CLI
#: help can name the same number.
GRAPH_FRESH_WARN_PCT = 50.0


@dataclass(frozen=True, slots=True)
class ProbeSpec:
    """One registered probe.

    Attributes:
        id: Stable snake_case id (the config toggle key).
        surface: The vesma surface the probe exercises.
        description: One line — what the probe verifies.
        toggle: Default on/off when the config ``probes`` dict does not
            name this id (``{}`` = every probe at its default).
        key_metrics: Ordered headline-metric preference for the
            renderers (first key PRESENT in a result's metrics wins);
            the registry is the single point of truth for "which number
            represents this probe at a glance".
    """

    id: str
    surface: str
    description: str
    toggle: bool
    key_metrics: tuple[str, ...] = ()


#: The ordered registry (the run order). KEEP IN SYNC with
#: ``PROBE_FUNCS`` in :mod:`vesma.health.probes` — a registry entry
#: without an implementation (or the reverse) is pinned as an error by
#: the registry-consistency test.
PROBES: list[ProbeSpec] = [
    ProbeSpec(
        id="store_roundtrip",
        surface="memory",
        description=(
            "Add a tagged probe memory row, find it by its unique nonce, "
            "delete it by id in finally (a leftover row = FAIL)"
        ),
        toggle=True,
        key_metrics=("chars_written",),
    ),
    ProbeSpec(
        id="compress_retrieve",
        surface="ccr",
        description=(
            "Compress synthetic text, retrieve the original back, verify "
            "the strict negatives (bogus hash, wrong-issuer validation)"
        ),
        toggle=True,
        key_metrics=("reduction_pct",),
    ),
    ProbeSpec(
        id="assemble_usage",
        surface="context",
        description=(
            "Run the assemble pipeline in-process, verify a metrics_id is "
            "issued and an empty-touched usage_report is accepted"
        ),
        toggle=True,
        key_metrics=("blocks_included",),
    ),
    ProbeSpec(
        id="graph_status",
        surface="code-graph",
        description=(
            "Read-only registered-projects status: registrations, missing "
            "roots, poisoned files, parse errors, freshness (no reindex)"
        ),
        toggle=True,
        key_metrics=("fresh_pct", "projects"),
    ),
    ProbeSpec(
        id="recall_recency",
        surface="memory",
        description=(
            "Run a fixed probe query and record the top hit's age; WARN "
            "only on a staleness inversion (older row above a fresher one)"
        ),
        toggle=True,
        key_metrics=("top_age_days",),
    ),
    ProbeSpec(
        id="transport",
        surface="service",
        description=(
            "Reachability of the configured local service surfaces (API "
            "endpoint) with a short timeout; SKIP when no service runs"
        ),
        toggle=True,
        key_metrics=("api_port",),
    ),
    ProbeSpec(
        id="hooks_wiring",
        surface="hooks",
        description=(
            "Informational: hooks config present, lifecycle hook count and "
            "the autocompression knob state (OK/SKIP only, never FAILs)"
        ),
        toggle=True,
        key_metrics=("lifecycle_hooks",),
    ),
]

#: Populated by :mod:`vesma.health.probes` at import time (it imports
#: this module — the registry stays dependency-free of the
#: implementations).
PROBE_FUNCS: dict[str, Callable[..., ProbeResult]] = {}

PROBE_IDS: frozenset[str] = frozenset(spec.id for spec in PROBES)


def get_probe_spec(probe_id: str) -> ProbeSpec | None:
    """The registry spec for ``probe_id``, or ``None`` when unknown."""
    for spec in PROBES:
        if spec.id == probe_id:
            return spec
    return None


def validate_probe_ids(ids: Iterable[str]) -> None:
    """Refuse unknown probe ids LOUDLY (config-validation contract).

    Called by the ``HealthCheckConfig.probes`` validator (an unknown key
    in the config dict is a config error) and by the CLI ``--probe``
    option (an unknown value is a usage error — exit 2).
    """
    unknown = sorted(i for i in ids if i not in PROBE_IDS)
    if unknown:
        raise ValueError(
            f"unknown health-check probe id(s): {', '.join(unknown)} "
            f"(known ids: {', '.join(spec.id for spec in PROBES)})"
        )
