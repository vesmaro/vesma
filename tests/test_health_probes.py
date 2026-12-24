"""Wave 5a3651de — probe-level behavior tests (real managers, tmp stores).

Every probe runs IN-PROCESS over a real :class:`MemoryManager` built on
a tmp data dir (the test_ccr.py manager idiom), so these are contract
tests over the real storage/CCR/assemble/graph paths — no fakes except
where a fault is deliberately injected (delete failure, inverted
ranking, dead endpoint).

Pinned behaviors:

* ``store_roundtrip`` — OK + ZERO leftover rows; a failed delete is a
  FAIL (the leftover-row contract);
* ``compress_retrieve`` — marker-shaped roundtrip + strict negatives
  (bogus hash, wrong-issuer validation, hash-only refusal under
  ``ccr.validate_markers=true``); green at BOTH validate_markers values
  (A2 review F2 — the historical bug was a hash-only positive leg);
  SKIP when ``ccr.enabled=false``;
* ``assemble_usage`` — metrics_id issued + empty-touched usage_report
  accepted; SKIP when the vitals plane is disabled;
* ``graph_status`` — read-only (no reindex), SKIP when the graph is
  disabled, WARN carries anomalies in metrics;
* ``recall_recency`` — never FAILs; SKIP on an empty store; WARN on a
  staleness inversion (fresher row ranked below an older top-1);
* ``transport`` — SKIP when no supervisor answers (CLI-only install);
  OK/FAIL driven by the endpoint checker when it does;
* ``hooks_wiring`` — informational OK with the knob metrics.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from vesma.config import Settings
from vesma.health import probes as probe_mod
from vesma.health.protocol import ProbeStatus
from vesma.manager import MemoryManager
from vesma.models import Memory, MemoryCreate, SearchResult

PROJECT_TAG = "health-proj"

KW: dict[str, Any] = {"timeout_s": 5.0, "project_tag": PROJECT_TAG}


@pytest.fixture
def manager() -> Iterator[MemoryManager]:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        settings = Settings(
            vesma={
                "vault_path": str(tmp / "vault"),
                "data_dir": str(tmp / "data"),
                "db_name": "test.db",
            },
            scanner={"enabled": False},
            vitals={"enabled": True},
            ccr={"min_size_chars": 100, "max_entries": 100, "ttl_days": 1},
        )
        settings.resolve_paths()
        mgr = MemoryManager(settings)
        yield mgr
        mgr.close()


def _seed(mgr: MemoryManager, content: str, nonce: str = "") -> Memory:
    return mgr.add(
        MemoryCreate(
            content=content,
            title=f"seed {nonce}" if nonce else None,
            tags=[
                f"project:{PROJECT_TAG}",
                "agent:health-check",
                "vesma:note",
            ],
        ),
        project=PROJECT_TAG,
        agent="health-check",
    )


# ── store_roundtrip ───────────────────────────────────────────────────────────


class TestStoreRoundtrip:
    def test_ok_and_no_leftover_row(self, manager: MemoryManager) -> None:
        result = probe_mod.run_store_roundtrip(manager, **KW)
        assert result.status is ProbeStatus.OK
        assert result.metrics["deleted"] == 1
        assert result.metrics["hits"] >= 1
        # The probe's write must be GONE — no row carries the tag.
        leftovers = manager.search("health-probe", tags=["health-probe"], include_raw=True)
        assert leftovers == []

    def test_failed_delete_is_fail(self, manager: MemoryManager) -> None:
        from unittest.mock import patch

        with patch.object(MemoryManager, "delete", return_value=False):
            result = probe_mod.run_store_roundtrip(manager, **KW)
        assert result.status is ProbeStatus.FAIL
        assert "could NOT be deleted" in result.detail
        # The injected delete no-op left a row — clean it up for the
        # isolation guard (the patch is released before we look).
        stale = manager.search("health-probe", tags=["health-probe"], include_raw=True)
        for hit in stale:
            assert manager.delete(hit.memory.id)

    def test_write_and_read_surface_agree(self, manager: MemoryManager) -> None:
        result = probe_mod.run_store_roundtrip(manager, **KW)
        assert result.metrics["chars_written"] > 0
        assert "roundtrip ok" in result.detail

    def test_written_but_not_surfaced_is_fail(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A row written but never surfaced by the nonce search is a FAIL
        (the add→search roundtrip leg), even when the delete succeeds."""
        from unittest.mock import patch

        with (
            patch.object(MemoryManager, "search", return_value=[]),
            patch.object(MemoryManager, "delete", return_value=True),
        ):
            result = probe_mod.run_store_roundtrip(manager, **KW)
        assert result.status is ProbeStatus.FAIL
        assert "did not surface" in result.detail


# ── compress_retrieve ─────────────────────────────────────────────────────────


class TestCompressRetrieve:
    def test_roundtrip_and_strict_negatives(self, manager: MemoryManager) -> None:
        result = probe_mod.run_compress_retrieve(manager, **KW)
        assert result.status is ProbeStatus.OK
        assert result.metrics["original_chars"] >= 500
        assert result.metrics["roundtrip_ok"] == 1
        assert result.metrics["negatives_ok"] == 1
        assert result.metrics["hash_only_closure"] == "skipped-lax"
        assert result.metrics["redactions"] == 0  # synthetic text: no secrets

    @pytest.mark.parametrize("strict", [False, True], ids=["lax", "strict"])
    def test_green_at_both_validate_marker_modes(
        self, manager: MemoryManager, strict: bool
    ) -> None:
        """Strict-compat pin (A2 review F2): the probe must stay green at
        BOTH ``ccr.validate_markers`` values. The historical FAIL was a
        hash-only roundtrip leg refused by a WORKING strict gate — the
        positive leg is marker-shaped now, so the gate runs on the
        probe's own issuer and passes; the hash-only closure leg asserts
        the refusal under strict and reports skipped under lax."""
        manager.settings.ccr.validate_markers = strict
        result = probe_mod.run_compress_retrieve(manager, **KW)
        assert result.status is ProbeStatus.OK, result.detail
        assert result.metrics["roundtrip_ok"] == 1
        assert result.metrics["negatives_ok"] == 1
        expected = "refused-ok" if strict else "skipped-lax"
        assert result.metrics["hash_only_closure"] == expected

    def test_hash_only_closure_refuses_under_strict(self, manager: MemoryManager) -> None:
        """Manager-side pin of the negative leg's contract: an
        issuer-stamped row redeemed HASH-ONLY under strict comes back
        refused with the fixed reason and no content; the marker-shaped
        redemption of the same row succeeds."""
        manager.settings.ccr.validate_markers = True
        text = probe_mod._synthetic_ccr_text("closed1", deep=False)
        compressed = manager.compress_content(
            text, project=PROJECT_TAG, agent="health-check", session="health-closed1"
        )
        h = str(compressed["hash"])
        refused = manager.retrieve_content(h, project=PROJECT_TAG)
        assert refused.get("refused") is True
        assert refused.get("reason") == "marker validation required"
        assert "original" not in refused
        ok = manager.retrieve_content(
            h,
            project=PROJECT_TAG,
            original_chars=int(compressed["original_size"]),
            agent="health-check",
            session="health-closed1",
        )
        assert ok.get("found") and ok.get("original") == text

    def test_skip_when_ccr_disabled(self, manager: MemoryManager) -> None:
        manager.settings.ccr.enabled = False
        result = probe_mod.run_compress_retrieve(manager, **KW)
        assert result.status is ProbeStatus.SKIP

    def test_skip_when_compress_yields_no_marker(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A compress below the marker floor (no hash) is honest SKIP —
        nothing to verify, not a failure."""
        monkeypatch.setattr(manager, "compress_content", lambda *a, **k: {"reduction_pct": 0.0})
        result = probe_mod.run_compress_retrieve(manager, **KW)
        assert result.status is ProbeStatus.SKIP
        assert "no marker hash" in result.detail

    def test_fail_when_roundtrip_breaks(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.ccr import retrieve as real_retrieve

        def broken_retrieve(*args: Any, **kwargs: Any) -> dict[str, Any]:
            payload = real_retrieve(*args, **kwargs)
            if payload.get("found"):
                payload["original"] = "corrupted"
            return payload

        # The probe reaches retrieval through the manager's CCR helper;
        # patch the underlying ccr.retrieve the manager delegates to.
        import vesma.ccr as ccr_mod

        monkeypatch.setattr(ccr_mod, "retrieve", broken_retrieve)
        result = probe_mod.run_compress_retrieve(manager, **KW)
        assert result.status is ProbeStatus.FAIL
        assert "roundtrip" in result.detail


# ── assemble_usage ────────────────────────────────────────────────────────────


class TestAssembleUsage:
    def test_metrics_id_issued_and_usage_accepted(self, manager: MemoryManager) -> None:
        result = probe_mod.run_assemble_usage(manager, **KW)
        assert result.status is ProbeStatus.OK, result.detail
        assert result.metrics["usage_row"] >= 0
        assert "metrics_id" in result.detail

    def test_skip_when_vitals_plane_disabled(self, manager_vitals_off: MemoryManager) -> None:
        result = probe_mod.run_assemble_usage(manager_vitals_off, **KW)
        assert result.status is ProbeStatus.SKIP
        assert "vitals" in result.detail

    def test_skip_when_no_metrics_id_issued(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Assemble ran but the vitals boundary issued no id → SKIP."""
        monkeypatch.setattr(manager, "record_assemble_vitals", lambda *_a, **_k: None)
        result = probe_mod.run_assemble_usage(manager, **KW)
        assert result.status is ProbeStatus.SKIP
        assert "no metrics_id" in result.detail

    def test_fail_when_usage_report_refused(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An id issued but the empty-touched report refused → FAIL."""
        monkeypatch.setattr(manager, "record_usage_vitals", lambda *_a, **_k: None)
        result = probe_mod.run_assemble_usage(manager, **KW)
        assert result.status is ProbeStatus.FAIL
        assert "NOT accepted" in result.detail


@pytest.fixture
def manager_vitals_off() -> Iterator[MemoryManager]:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        settings = Settings(
            vesma={
                "vault_path": str(tmp / "vault"),
                "data_dir": str(tmp / "data"),
                "db_name": "test.db",
            },
            scanner={"enabled": False},
            vitals={"enabled": False},
        )
        settings.resolve_paths()
        mgr = MemoryManager(settings)
        yield mgr
        mgr.close()


# ── graph_status ──────────────────────────────────────────────────────────────


class _FakeGraphSvc:
    """Stand-in for the codegraph service (the probe reads only)."""

    def __init__(self, projects: list[dict[str, Any]], status_payload: dict[str, Any]) -> None:
        self._projects = projects
        self._status_payload = status_payload
        self.status_calls: list[str] = []

    def list_graph_projects(self, *, agent: str) -> dict[str, Any]:
        return {"projects": list(self._projects)}

    def status(self, project: str, *, agent: str) -> dict[str, Any]:
        self.status_calls.append(project)
        return dict(self._status_payload)


class TestGraphStatus:
    def test_ok_on_empty_registration_set(self, manager: MemoryManager) -> None:
        result = probe_mod.run_graph_status(manager, **KW)
        assert result.status is ProbeStatus.OK
        assert result.metrics["projects"] == 0

    def test_read_only_no_reindex(self, manager: MemoryManager) -> None:
        """The probe must call NO index/mutation surface — only reads."""
        from unittest.mock import patch

        with (
            patch.object(type(manager.get_codegraph_service()), "index_project") as idx,
            patch.object(type(manager.get_codegraph_service()), "register_project") as reg,
        ):
            probe_mod.run_graph_status(manager, **KW)
            idx.assert_not_called()
            reg.assert_not_called()

    def test_skip_when_graph_disabled(self, manager: MemoryManager) -> None:
        manager.settings.code_graph.enabled = False
        result = probe_mod.run_graph_status(manager, **KW)
        assert result.status is ProbeStatus.SKIP
        assert "not configured" in result.detail

    def test_warn_on_anomalies(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One root_missing row + parse errors + low freshness → WARN, the
        anomalies named in detail and carried in metrics (never FAIL)."""
        svc = _FakeGraphSvc(
            projects=[
                {"project": "p1", "registered": True, "root_missing": True, "files": 10},
            ],
            status_payload={"parse_error_count": 2, "staleness": {"fresh_percent": 12.5}},
        )
        monkeypatch.setattr("vesma.codegraph.service.get_graph_service", lambda _mgr: svc)
        result = probe_mod.run_graph_status(manager, **KW)
        assert result.status is ProbeStatus.WARN
        assert result.metrics["projects"] == 1
        assert result.metrics["root_missing"] == 1
        assert result.metrics["parse_errors"] == 2
        assert result.metrics["fresh_pct"] == 12.5
        assert "missing root" in result.detail
        assert "parse error" in result.detail
        assert "12.5%" in result.detail

    def test_detail_read_cap_is_bounded(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Six registered projects → exactly GRAPH_STATUS_DETAIL_CAP
        per-project status reads (a bounded read by contract)."""
        from vesma.health.registry import GRAPH_STATUS_DETAIL_CAP

        svc = _FakeGraphSvc(
            projects=[
                {"project": f"p{i}", "registered": True, "root_missing": False, "files": 5}
                for i in range(6)
            ],
            status_payload={"parse_error_count": 0, "staleness": {"fresh_percent": 99.0}},
        )
        monkeypatch.setattr("vesma.codegraph.service.get_graph_service", lambda _mgr: svc)
        result = probe_mod.run_graph_status(manager, **KW)
        assert result.status is ProbeStatus.OK
        assert len(svc.status_calls) == GRAPH_STATUS_DETAIL_CAP


# ── recall_recency ────────────────────────────────────────────────────────────


class TestRecallRecency:
    def test_skip_on_empty_store(self, manager: MemoryManager) -> None:
        result = probe_mod.run_recall_recency(manager, **KW)
        assert result.status is ProbeStatus.SKIP

    def test_ok_with_hit_and_age_metric(self, manager: MemoryManager) -> None:
        _seed(manager, "a checkpoint about the health probe registry")
        result = probe_mod.run_recall_recency(manager, **KW)
        assert result.status is ProbeStatus.OK, result.detail
        assert result.metrics["hits"] >= 1
        assert "top_age_days" in result.metrics

    def test_warn_on_staleness_inversion(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Top hit OLDER than a fresher match below it → WARN (never FAIL)."""
        now = datetime.now(UTC)

        def _hit(days_old: int, suffix: str) -> SearchResult:
            mem = Memory(
                content=f"a checkpoint {suffix}",
                created_at=now - timedelta(days=days_old),
                tags=[f"project:{PROJECT_TAG}", "agent:x", "vesma:note"],
            )
            return SearchResult(memory=mem, score=1.0, search_type="fts")

        stale_top = [_hit(90, "old"), _hit(1, "fresh")]
        monkeypatch.setattr(manager, "search", lambda *a, **k: stale_top)
        result = probe_mod.run_recall_recency(manager, **KW)
        assert result.status is ProbeStatus.WARN
        assert result.metrics["inversions"] == 1
        assert result.metrics["top_age_days"] == 90

    def test_naive_created_at_never_fails(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """tz-naive created_at rows exist in the wild (the import path
        falls back to naive datetime.now()) — the probe normalizes them
        BEFORE the arithmetic and stays OK/WARN, never FAIL."""
        naive_top = SearchResult(
            memory=Memory(
                content="a checkpoint with a naive stamp",
                created_at=datetime.now(),
                tags=[f"project:{PROJECT_TAG}", "agent:x", "vesma:note"],
            ),
            score=1.0,
            search_type="fts",
        )
        naive_fresher = SearchResult(
            memory=Memory(
                content="a fresher checkpoint, also naive",
                created_at=datetime.now() + timedelta(minutes=1),
                tags=[f"project:{PROJECT_TAG}", "agent:x", "vesma:note"],
            ),
            score=0.9,
            search_type="fts",
        )

        # Naive top hit alone: OK with a real age metric.
        monkeypatch.setattr(manager, "search", lambda *a, **k: [naive_top])
        result = probe_mod.run_recall_recency(manager, **KW)
        assert result.status is ProbeStatus.OK, result.detail
        assert result.metrics["top_age_days"] == 0

        # Naive hits in BOTH scan positions (the inversion arithmetic):
        # still never FAIL.
        monkeypatch.setattr(manager, "search", lambda *a, **k: [naive_top, naive_fresher])
        result = probe_mod.run_recall_recency(manager, **KW)
        assert result.status is ProbeStatus.WARN
        assert result.metrics["inversions"] == 1

    def test_never_fails_on_internal_error(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken_search(*_a: Any, **_k: Any) -> list[SearchResult]:
            raise RuntimeError("synthetic search crash")

        monkeypatch.setattr(manager, "search", broken_search)
        result = probe_mod.run_recall_recency(manager, **KW)
        assert result.status is ProbeStatus.SKIP  # never FAIL, by contract
        assert "synthetic search crash" in result.detail


# ── transport ─────────────────────────────────────────────────────────────────


class TestTransport:
    def test_skip_when_no_supervisor(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("vesma.service.doctor_checks.supervisor_alive", lambda: False)
        result = probe_mod.run_transport(manager, **KW)
        assert result.status is ProbeStatus.SKIP
        assert result.metrics["supervisor_alive"] == 0

    def test_ok_when_endpoint_reachable(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.service.health import ProbeResult as SvcProbeResult

        monkeypatch.setattr("vesma.service.doctor_checks.supervisor_alive", lambda: True)

        class _Reachable:
            def __init__(self, *_a: Any, **_k: Any) -> None:
                self.name = "tcp"

            def check(self) -> SvcProbeResult:
                return SvcProbeResult(True, "tcp connect ok (fake)")

        monkeypatch.setattr("vesma.service.health.TcpChecker", _Reachable)
        result = probe_mod.run_transport(manager, **KW)
        assert result.status is ProbeStatus.OK
        assert result.metrics["supervisor_alive"] == 1

    def test_fail_when_supervisor_alive_but_endpoint_dead(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.service.health import ProbeResult as SvcProbeResult

        monkeypatch.setattr("vesma.service.doctor_checks.supervisor_alive", lambda: True)

        class _Dead:
            def __init__(self, *_a: Any, **_k: Any) -> None:
                self.name = "tcp"

            def check(self) -> SvcProbeResult:
                return SvcProbeResult(False, "tcp connect failed: ConnectionRefusedError")

        monkeypatch.setattr("vesma.service.health.TcpChecker", _Dead)
        result = probe_mod.run_transport(manager, **KW)
        assert result.status is ProbeStatus.FAIL
        assert "unreachable" in result.detail


# ── hooks_wiring ──────────────────────────────────────────────────────────────


class TestHooksWiring:
    def test_informational_ok_with_knob_metrics(self, manager: MemoryManager) -> None:
        from vesma.hooks import HOOK_ACTIONS

        result = probe_mod.run_hooks_wiring(manager, **KW)
        assert result.status is ProbeStatus.OK
        # The metric is DERIVED from the hooks registry, never hardcoded.
        assert result.metrics["lifecycle_hooks"] == len(HOOK_ACTIONS)
        assert "auto_compress" in result.metrics

    def test_ok_or_skip_only_never_fails(self, manager: MemoryManager) -> None:
        result = probe_mod.run_hooks_wiring(manager, **KW)
        assert result.status in (ProbeStatus.OK, ProbeStatus.SKIP)
