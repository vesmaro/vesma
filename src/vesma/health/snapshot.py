"""Periodic health snapshot → one memory card (wave 5a3651de).

Pinned contract::

    def write_snapshot(manager, report, *, project_tag: str = "vesma") -> str:
        "Write one memory card summarizing the HealthReport; returns the memory id."

The card is the time-series anchor Leg B's trends render and the
owner's memory recall both read: timestamp, status counts, the
failing/warning probe ids with one-line details, and 3-5 key metrics
(compression ratio, recall top-age, graph fresh%). Content is a
COMPACT BOUNDED summary — no secrets, no tokens, no probe payloads;
every detail line comes from the probes' own secret-free ``detail``.

Idempotent per run: the run id (derived from ``started_at`` + the
result fingerprint) rides the content, so a replayed run writes a
byte-identical card body under a new row id rather than inventing a
second narrative.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from vesma.health.protocol import HealthReport, ProbeStatus
from vesma.health.registry import PROBE_AGENT

if TYPE_CHECKING:
    from vesma.manager import MemoryManager

__all__ = ["SNAPSHOT_TAG", "write_snapshot"]

#: The marker tag every snapshot card carries (alongside the project
#: tag and ``vesma:checkpoint``) — the recall handle the periodic-run
#: docs point at.
SNAPSHOT_TAG = "health-check"

#: Hard char cap for the card body (bounded size by contract).
_SNAPSHOT_MAX_CHARS = 1500

#: Detail lines shown per non-OK probe before "…and N more".
_SNAPSHOT_DETAIL_CAP = 6


def _run_id(report: HealthReport) -> str:
    """Stable short run id (idempotency marker in the card content)."""
    fingerprint = "|".join(f"{r.probe_id}:{r.status.value}" for r in report.results)
    digest = hashlib.sha256(f"{report.started_at}|{fingerprint}".encode()).hexdigest()
    return f"hc-{digest[:12]}"


def _key_metrics(report: HealthReport) -> list[str]:
    """3-5 headline metrics from the probe results (metric name = value)."""
    wanted: list[tuple[str, str]] = []
    for r in report.results:
        for key in ("reduction_pct", "top_age_days", "fresh_pct", "blocks_included"):
            if key in r.metrics:
                value = r.metrics[key]
                rendered = f"{value:g}" if isinstance(value, float) else str(value)
                wanted.append((f"{r.probe_id}.{key}", rendered))
                break
    return [f"{name}={value}" for name, value in wanted[:5]]


def write_snapshot(
    manager: MemoryManager, report: HealthReport, *, project_tag: str = "vesma"
) -> str:
    """Write ONE memory card summarizing ``report``; return its memory id.

    Tags: ``project:<project_tag>`` + ``vesma:checkpoint`` +
    ``health-check`` (+ ``agent:health-check`` — the two-layer tag
    contract needs the identity tag, and the doctor's tag-contract
    audit flags rows without one; the brief's pinned tag list is a
    subset of what lands).

    The write goes through the manager's normal ``add`` path (write-path
    secret scan included). Raises whatever ``add`` raises — the CALLER
    (the CLI ``--snapshot`` leg) owns the error surfacing.
    """
    from vesma.models import MemoryCreate

    summary = report.summary
    lines: list[str] = [
        f"vesma health-check snapshot {report.started_at} (run {_run_id(report)})",
        f"counts: ok={summary['ok']} warn={summary['warn']} "
        f"fail={summary['fail']} skip={summary['skip']}",
    ]

    attention = [r for r in report.results if r.status in (ProbeStatus.FAIL, ProbeStatus.WARN)]
    if attention:
        lines.append("attention:")
        for r in attention[:_SNAPSHOT_DETAIL_CAP]:
            lines.append(f"  {r.probe_id} [{r.status.value}] {r.detail}")
        if len(attention) > _SNAPSHOT_DETAIL_CAP:
            lines.append(f"  …and {len(attention) - _SNAPSHOT_DETAIL_CAP} more")
    else:
        lines.append("attention: none — no failing or warning probes")

    metrics = _key_metrics(report)
    if metrics:
        lines.append("key metrics: " + "; ".join(metrics))

    content = "\n".join(lines)
    if len(content) > _SNAPSHOT_MAX_CHARS:  # bounded size, by contract
        content = content[: _SNAPSHOT_MAX_CHARS - 1] + "…"

    memory = manager.add(
        MemoryCreate(
            content=content,
            title=f"vesma health snapshot {_run_id(report)}",
            tags=[
                f"project:{project_tag}",
                f"agent:{PROBE_AGENT}",
                "vesma:checkpoint",
                SNAPSHOT_TAG,
            ],
        ),
        project=project_tag,
        agent=PROBE_AGENT,
    )
    return memory.id
