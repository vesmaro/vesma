"""Shared health-check types — the wave 5a3651de design contract.

Both legs (A: probes/runner/report/CLI, B: history store/trends/snapshot
wiring) compile against THESE types; changing a field here is a wave-wide
contract change. The shapes mirror :mod:`vesma.cli.doctor`'s
``CheckStatus``/``CheckResult`` pattern, narrowed for probe semantics:

* ``OK``/``WARN``/``FAIL``/``SKIP`` (doctor's PASS renames to OK so the
  JSON status vocabulary reads ``ok`` — the schema key set is pinned);
* ``metrics`` is a small bounded JSON-safe dict (values int/float/str
  only — the JSON schema is pin-tested);
* ``detail`` is ONE line, human-readable, secret-free (probe rows never
  carry secret material — masked aggressively by contract).

A probe result never raises out: the runner (:mod:`vesma.health.runner`)
catches every probe exception and converts it into a ``FAIL`` result.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

__all__ = ["HealthReport", "ProbeResult", "ProbeStatus"]


class ProbeStatus(StrEnum):
    """One probe's verdict.

    ``SKIP`` (never ``FAIL``) is the verdict for "this surface is not
    configured/enabled in this installation"; ``FAIL`` is reserved for
    "configured but broken".
    """

    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """One probe's outcome.

    Attributes:
        probe_id: Stable snake_case id, e.g. ``"compress_retrieve"`` —
            the join key for the config ``probes`` toggle dict, the
            history store (Leg B) and the trends renderer (Leg B).
        surface: Surface name, e.g. ``"memory"``, ``"ccr"``,
            ``"context"``, ``"code-graph"``, ``"service"``, ``"hooks"``.
        status: See :class:`ProbeStatus`.
        latency_ms: Wall-clock duration of the probe body.
        metrics: Small, bounded, JSON-safe (int/float/str values only).
        detail: One line, human-readable, secret-free.
    """

    probe_id: str
    surface: str
    status: ProbeStatus
    latency_ms: float
    metrics: dict[str, int | float | str]
    detail: str


@dataclass(frozen=True, slots=True)
class HealthReport:
    """One health-check run over the probe registry.

    Attributes:
        started_at: ISO-8601 UTC timestamp of the run start.
        duration_ms: Wall-clock duration of the whole run.
        results: One result per executed probe (registry order; a probe
            disabled by the config ``probes`` toggle is absent, not
            SKIP — it did not run).
    """

    started_at: str
    duration_ms: float
    results: tuple[ProbeResult, ...]

    @property
    def summary(self) -> dict[str, int]:
        """Status counts — exactly the four schema keys, always present."""
        counts = {"ok": 0, "warn": 0, "fail": 0, "skip": 0}
        for r in self.results:
            counts[r.status.value] += 1
        return counts
