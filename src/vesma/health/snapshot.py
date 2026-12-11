"""Periodic health snapshot → one memory card (wave 5a3651de).

Pinned contract::

    def write_snapshot(manager, report, *, project_tag: str = "vesma",
                       run_id: str | None = None) -> str:
        "Write one memory card summarizing the HealthReport; returns the memory id."

The card is the time-series anchor Leg B's trends render and the
owner's memory recall both read: timestamp, status counts, the
failing/warning probe ids with one-line details, and 3-5 key metrics
(compression ratio, recall top-age, graph fresh%). Content is a
COMPACT BOUNDED summary — no secrets, no tokens, no probe payloads;
every detail line comes from the probes' own secret-free ``detail``.

Run identity: the card rides the run id the CLI minted for THIS
invocation (``run_id=...`` — the same id the history rows carry, so
card and trend rows join). Without it (library callers, backward
compat) the id is derived from ``started_at`` + the result
fingerprint: idempotent per run — a replayed run writes a
byte-identical card body under a new row id rather than inventing a
second narrative.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from vesma.health.protocol import HealthReport, ProbeStatus
from vesma.health.registry import PROBE_AGENT, get_probe_spec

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


def _run_id(report: HealthReport, run_id: str | None = None) -> str:
    """The card's run id: the caller's invocation id when provided
    (the CLI's one-identity-per-run contract), else the derived
    short digest (idempotency marker for library callers)."""
    if run_id is not None:
        return run_id
    fingerprint = "|".join(f"{r.probe_id}:{r.status.value}" for r in report.results)
    digest = hashlib.sha256(f"{report.started_at}|{fingerprint}".encode()).hexdigest()
    return f"hc-{digest[:12]}"


def _key_metrics(report: HealthReport) -> list[str]:
    """3-5 headline metrics from the probe results (metric name = value).

    The per-probe preference lives on the registry
    (``ProbeSpec.key_metrics`` — shared with the report renderer);
    first PRESENT key wins, per result, in report order, capped at 5.
    """
    wanted: list[tuple[str, str]] = []
    for r in report.results:
        spec = get_probe_spec(r.probe_id)
        preference = spec.key_metrics if spec is not None else ()
        for key in preference:
            if key in r.metrics:
                value = r.metrics[key]
                rendered = f"{value:g}" if isinstance(value, float) else str(value)
                wanted.append((f"{r.probe_id}.{key}", rendered))
                break
    return [f"{name}={value}" for name, value in wanted[:5]]


def write_snapshot(
    manager: MemoryManager,
    report: HealthReport,
    *,
    project_tag: str = "vesma",
    run_id: str | None = None,
) -> str:
    """Write ONE memory card summarizing ``report``; return its memory id.

    Tags: ``project:<project_tag>`` + ``vesma:checkpoint`` +
    ``health-check`` (+ ``agent:health-check`` — the two-layer tag
    contract needs the identity tag, and the doctor's tag-contract
    audit flags rows without one; the brief's pinned tag list is a
    subset of what lands).

    ``run_id``: the CLI-minted invocation id riding the card content
    and title (the same id the history rows carry); ``None`` keeps the
    derived digest form. The JSON/history payload stays frozen at v1 —
    the id rides the card TEXT only.

    The write goes through the manager's normal ``add`` path (write-path
    secret scan included). Raises whatever ``add`` raises — the CALLER
    (the CLI ``--snapshot`` leg) owns the error surfacing.
    """
    from vesma.models import MemoryCreate

    card_run_id = _run_id(report, run_id)
    summary = report.summary
    lines: list[str] = [
        f"vesma health-check snapshot {report.started_at} (run {card_run_id})",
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
            title=f"vesma health snapshot {card_run_id}",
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
