"""Snapshot card writer (card 5a3651de) — unit pins over a capture manager.

Contract under test:

* the card body is BOUNDED (<= 1500 chars) even under a wall of WARN
  details — the overflow collapses to "…and N more" inside the cap;
* an all-clean report answers "attention: none" — never an empty
  attention section;
* the card content is DETERMINISTIC for one report (byte-identical on
  a replayed write — the derived run id is a pure function of
  started_at + the result fingerprint);
* an explicit ``run_id`` (the CLI's one-identity-per-run contract)
  rides BOTH the card content and the title (A4).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from vesma.health.protocol import HealthReport, ProbeResult, ProbeStatus
from vesma.health.snapshot import write_snapshot

_STARTED_AT = "2026-12-11T09:00:00+00:00"


class _CaptureManager:
    """Records MemoryCreate payloads; hands back a stand-in row."""

    def __init__(self) -> None:
        self.creates: list[Any] = []

    def add(self, create: Any, *, project: str, agent: str) -> Any:
        self.creates.append({"create": create, "project": project, "agent": agent})
        return SimpleNamespace(id=f"mem-{len(self.creates)}")


def _res(
    probe_id: str,
    status: ProbeStatus,
    *,
    detail: str = "one line",
    metrics: dict[str, int | float | str] | None = None,
) -> ProbeResult:
    return ProbeResult(
        probe_id=probe_id,
        surface="memory",
        status=status,
        latency_ms=1.0,
        metrics=metrics if metrics is not None else {"k": 1},
        detail=detail,
    )


def _report(*results: ProbeResult) -> HealthReport:
    return HealthReport(started_at=_STARTED_AT, duration_ms=42.0, results=tuple(results))


def test_card_body_bounded_and_overflow_collapses() -> None:
    """10 WARN probes x 200-char details: the content stays under the
    hard cap and names the overflow ("…and N more") INSIDE it."""
    mgr = _CaptureManager()
    report = _report(
        *(_res(f"probe_{i:02d}", ProbeStatus.WARN, detail="w" * 200) for i in range(10))
    )
    write_snapshot(mgr, report, project_tag="vesma")
    content: str = mgr.creates[0]["create"].content
    assert len(content) <= 1500
    assert "…and 4 more" in content  # 10 WARN - 6 shown = 4, named within the cap
    assert "probe_00 [warn]" in content
    assert "probe_05 [warn]" in content


def test_all_ok_report_answers_attention_none() -> None:
    mgr = _CaptureManager()
    write_snapshot(mgr, _report(_res("store_roundtrip", ProbeStatus.OK)), project_tag="vesma")
    content: str = mgr.creates[0]["create"].content
    assert "attention: none" in content
    assert "counts: ok=1 warn=0 fail=0 skip=0" in content


def test_same_report_writes_byte_identical_content() -> None:
    """Idempotency: the derived run id is a pure function of the report —
    a replayed write produces the same card body."""
    report = _report(
        _res("compress_retrieve", ProbeStatus.WARN, metrics={"reduction_pct": 0.4}),
        _res("graph_status", ProbeStatus.SKIP),
    )
    first = _CaptureManager()
    second = _CaptureManager()
    write_snapshot(first, report, project_tag="vesma")
    write_snapshot(second, report, project_tag="vesma")
    assert first.creates[0]["create"].content == second.creates[0]["create"].content
    assert first.creates[0]["create"].title == second.creates[0]["create"].title


def test_explicit_run_id_rides_content_and_title() -> None:
    """A4: the CLI-minted run id — not the derived digest — anchors the
    card, so the card and the history rows join on one id."""
    mgr = _CaptureManager()
    write_snapshot(
        mgr,
        _report(_res("store_roundtrip", ProbeStatus.OK)),
        project_tag="vesma",
        run_id="hc-20261211T090000Z-abcd1234",
    )
    create = mgr.creates[0]["create"]
    assert "(run hc-20261211T090000Z-abcd1234)" in create.content
    assert create.title == "vesma health snapshot hc-20261211T090000Z-abcd1234"


def test_key_metrics_come_from_the_registry_preference() -> None:
    """The card's headline metrics follow ProbeSpec.key_metrics (first
    present key wins, per probe, capped at 5 lines)."""
    mgr = _CaptureManager()
    report = _report(
        _res("compress_retrieve", ProbeStatus.OK, metrics={"reduction_pct": 91.5, "k": 2}),
        _res("graph_status", ProbeStatus.OK, metrics={"fresh_pct": 99.9, "projects": 3}),
        _res("recall_recency", ProbeStatus.OK, metrics={"top_age_days": 2}),
        _res("assemble_usage", ProbeStatus.OK, metrics={"blocks_included": 4}),
        _res("store_roundtrip", ProbeStatus.OK, metrics={"chars_written": 250}),
        _res("transport", ProbeStatus.OK, metrics={"api_port": 8789}),  # 6th — capped out
    )
    write_snapshot(mgr, report, project_tag="vesma")
    content: str = mgr.creates[0]["create"].content
    metrics_line = next(line for line in content.splitlines() if line.startswith("key metrics:"))
    assert "compress_retrieve.reduction_pct=91.5" in metrics_line
    assert "graph_status.fresh_pct=99.9" in metrics_line
    assert "recall_recency.top_age_days=2" in metrics_line
    assert "assemble_usage.blocks_included=4" in metrics_line
    assert "store_roundtrip.chars_written=250" in metrics_line
    assert "api_port" not in metrics_line  # the 6th headline is capped out
