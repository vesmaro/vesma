"""HealthReport renderers — plain text table + stable JSON (wave 5a3651de).

``render_json`` output shape is PINNED (schema ``vesma.health.v1`` —
key set and key order are pin-tested; the JSON object is the scripted /
CI surface):

.. code-block:: json

    {"schema": "vesma.health.v1", "started_at": "...", "duration_ms": 0,
     "results": [{"probe_id": "...", "surface": "...", "status": "ok",
                  "latency_ms": 0.0, "metrics": {}, "detail": "..."}],
     "summary": {"ok": 0, "warn": 0, "fail": 0, "skip": 0},
     "exit_code": 0}

``render_text`` is a plain (non-rich) fixed-width table — deterministic
under pipes and CI capture, one row per probe: id, surface, status,
latency, one key metric — plus the summary line.
"""

from __future__ import annotations

import json
from typing import Any

from rich.markup import escape as rich_escape

from vesma.health.protocol import HealthReport, ProbeResult
from vesma.health.registry import get_probe_spec

__all__ = ["HEALTH_SCHEMA_VERSION", "render_json", "render_text", "report_exit_code"]

#: The JSON schema tag — bump on ANY breaking shape change (Leg B and
#: the trends renderer consume this payload).
HEALTH_SCHEMA_VERSION = "vesma.health.v1"

#: Status display column (fixed width, plain text — no ANSI escapes so
#: the table stays pipe-safe).
_STATUS_MARKS = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL", "skip": "SKIP"}


def report_exit_code(report: HealthReport) -> int:
    """The pinned exit-code contract: 0 no FAIL, 1 at least one FAIL.

    WARN/SKIP never flip the exit code (doctor reserves 2 for
    warnings-only; HERE 2 is the config/usage error code, produced by
    the CLI layer — never by this function).
    """
    if any(r.status.value == "fail" for r in report.results):
        return 1
    return 0


def _key_metric(result: ProbeResult) -> str:
    """One readable key metric for the text row (``k=v``), or ``—``.

    The preference order lives ON the registry
    (``ProbeSpec.key_metrics`` — single point of truth, shared with the
    snapshot renderer); a result whose probe is unknown to the registry
    (drift) falls back to its first metric.
    """
    spec = get_probe_spec(result.probe_id)
    for key in spec.key_metrics if spec is not None else ():
        if key in result.metrics:
            value = result.metrics[key]
            if isinstance(value, float):
                return f"{key}={value:g}"
            return f"{key}={value}"
    first = next(iter(result.metrics.items()), None)
    if first is None:
        return "—"
    key, value = first
    return f"{key}={value}"


def render_text(report: HealthReport) -> str:
    """Plain fixed-width table (one row per probe) + the summary line.

    The DETAIL and KEY METRIC cells are rich-markup-escaped via the
    official :func:`rich.markup.escape`: the CLI prints this table
    through a markup-enabled Console, and probe-controlled text carrying
    a ``[...]`` sequence must not be parsed as markup.
    """
    lines: list[str] = []
    header = f"{'PROBE':<20} {'SURFACE':<11} {'STATUS':<6} {'MS':>8}  KEY METRIC"
    lines.append(header)
    lines.append("-" * len(header))
    for r in report.results:
        mark = _STATUS_MARKS[r.status.value]
        detail = r.detail if len(r.detail) <= 72 else r.detail[:69] + "…"
        # Rich markup escape, OFFICIAL rich.markup.escape — DETAIL and
        # KEY METRIC cells (str metric values are probe-controlled): the
        # CLI's Console has markup enabled, so a hostile ``[``-sequence
        # would raise a MarkupError mid-report or spoof styling. The
        # official escape also doubles PRECEDING BACKSLASHES — a hand
        # ``replace("[", "\\[")`` turns a literal ``\[/red]`` into a live
        # closing tag (MarkupError) and lets ``\[x]`` be eaten as a tag.
        # Truncate first so the bound never cuts an escape pair in half.
        detail = rich_escape(detail)
        row = (
            f"{r.probe_id:<20} {r.surface:<11} {mark:<6} {r.latency_ms:>8.1f}  "
            f"{rich_escape(_key_metric(r))}"
        )
        lines.append(row)
        lines.append(f"{'':<20} {'':<11} {'':<6} {'':>8}  {detail}")
    summary = report.summary
    lines.append("-" * len(header))
    lines.append(
        f"summary: ok={summary['ok']} warn={summary['warn']} "
        f"fail={summary['fail']} skip={summary['skip']} "
        f"({report.duration_ms:.0f} ms)"
    )
    return "\n".join(lines)


def render_json(report: HealthReport) -> str:
    """The pinned ``vesma.health.v1`` JSON payload (stable key order)."""
    payload: dict[str, Any] = {
        "schema": HEALTH_SCHEMA_VERSION,
        "started_at": report.started_at,
        "duration_ms": round(report.duration_ms, 2),
        "results": [
            {
                "probe_id": r.probe_id,
                "surface": r.surface,
                "status": r.status.value,
                "latency_ms": round(r.latency_ms, 2),
                "metrics": dict(r.metrics),
                "detail": r.detail,
            }
            for r in report.results
        ],
        "summary": report.summary,
        "exit_code": report_exit_code(report),
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)
