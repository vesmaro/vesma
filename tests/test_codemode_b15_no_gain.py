"""ADR-0053 B1.5 — the ``post_tool_call`` no-gain guard (defect 1611406c).

The defect: the hook returned ``compressed_text`` with NO gain
threshold — on real tool outputs (MCP JSON, file reads, bash) the
compression lands at ≈0% reduction, and the B1.1 wrapper dutifully
appended the near-verbatim ``additionalContext`` copy anyway. Measured
token-negative: 20 emissions ≈110K chars with ≈70K duplicates in the
window.

Pinned here:

* the knobs — ``hooks.min_output_chars`` (default 2,048 chars, 0
  disables the lower bound) and ``hooks.min_reduction_pct`` (default
  10.0 pct; 0 keeps only the expansion guard — a NEGATIVE reduction
  always skips) — and the born-final enum extension:
  ``CODEMODE_SKIP_REASONS`` gains ``no_gain``, and the signal
  reason-domain closes over the skip enum, so the B1.3 reconcile
  triage admits the slug automatically.
* the LOWER BOUND leg — an output below the floor skips BEFORE any
  compression attempt (the compress function is provably never
  invoked — no worker thread, no compress call, the cheap pre-check);
  ``compress_off`` semantics: raw passthrough, ``unscanned: true``,
  the typed fallback event.
* the GAIN THRESHOLD leg — a finished compression below the threshold
  has its ``compressed_text``/``marker``/``ccr`` WITHHELD (the
  response carries no content at all); the compress itself RAN and its
  cache row landed (the timeout path's accepted background-landing
  pattern — a later identical output hits the cache).
* the response contract stays ADDITIVE — the success shape is the
  pre-B1.5 shape; both no_gain shapes carry no content keys.
* the B1.2 ledger invariants hold for the new slug: ``kind='fallback'``
  rows in ``codemode_events`` (the same retention class — the 90-day
  TTL), int-only monotonic ``seq`` across slugs, the unscanned mark on
  every no_gain raw passthrough, and the B1.3 reconcile counts the row
  in m and attributes it in the reasons map — one skipped call is
  exactly 2 m-rows (the M10b ``tool_call`` diagnostic + the
  ``no_gain`` fallback), biasing drift NEGATIVE, which never alarms —
  the SAME semantics as every existing skip slug. No new server-minted
  keys anywhere near the client memory create/update paths.
* the REST surface answers the same ``skip_reason`` contract.

Sequential-suite discipline (owner directive 2026-10-06): this file is
self-isolated (tmp dirs, no live ~/.config, no live sidecar, no live
tmpfs ledger).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vesma.api import main as api_main
from vesma.api.main import app, lifespan
from vesma.config import Settings
from vesma.hooks import dispatch_hook
from vesma.manager import MemoryManager
from vesma.mcp_server import call_tool
from vesma.metrics.schema import (
    CODEMODE_CHANNEL_REASON_KEYS,
    CODEMODE_SKIP_REASONS,
    RETENTION_DAYS,
)
from vesma.metrics.sink import MetricsStore

PROJECT = "b15-proj"
AGENT = "b15-agent"
SESSION = "b15-session"

#: Below the default ``hooks.min_output_chars`` floor (2,048).
TINY_OUTPUT = "structured tool output " * 40  # 880 chars

#: A realistic over-the-floor output (the bound must not trip here).
BIG_OUTPUT = "structured tool output " * 120  # 2,640 chars

SUCCESS_KEYS = {
    "hook",
    "session",
    "project",
    "agent",
    "tool_name",
    "auto_compress",
    "compressed",
    "action",
    "ccr",
    "compressed_text",
    "marker",
}
NO_GAIN_KEYS = {
    "hook",
    "session",
    "project",
    "agent",
    "tool_name",
    "auto_compress",
    "compressed",
    "unscanned",
    "skip_reason",
    "note",
}


def _settings(tmp: Path, *, hooks: dict[str, Any] | None = None, **ccr: Any) -> Settings:
    # REAL B1.5 defaults for the guard knobs — this suite pins them.
    base_hooks: dict[str, Any] = {"auto_compress": False}
    base_hooks.update(hooks or {})
    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        ccr={"min_size_chars": 100, **ccr},  # type: ignore[arg-type]
        hooks=base_hooks,  # type: ignore[arg-type]
        code_graph={"enabled": True, "auto_index": False},
    )
    settings.resolve_paths()
    return settings


@pytest.fixture
def manager() -> Iterator[MemoryManager]:
    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = MemoryManager(_settings(Path(tmpdir)))
        yield mgr
        mgr.close()


def _skip_rows(mgr: MemoryManager) -> list[dict[str, Any]]:
    """All ``codemode_events`` rows, oldest first, meta parsed."""
    rows = (
        mgr._vitals_store._conn()
        .execute(
            "SELECT id, kind, verb, scan_redactions, meta_json FROM codemode_events ORDER BY id"
        )
        .fetchall()
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        meta = row["meta_json"]
        out.append(
            {
                "id": row["id"],
                "kind": row["kind"],
                "verb": row["verb"],
                "scan_redactions": row["scan_redactions"],
                "meta": json.loads(meta) if meta else {},
            }
        )
    return out


def _fallback_rows(mgr: MemoryManager) -> list[dict[str, Any]]:
    return [r for r in _skip_rows(mgr) if r["kind"] == "fallback"]


def _fake_ccr(reduction: float) -> dict[str, Any]:
    """A finished CCR envelope with a pinned gain (the B1.5 decision
    logic is pinned against THIS value, never against the filter's
    text-dependent behavior)."""
    marker = "[compressed: abc123 | 880→80 chars]"
    return {
        "compressed_text": f"{marker}\nbody",
        "hash": "abc123",
        "original_size": 880,
        "compressed_size": 80,
        "reduction_pct": reduction,
        "marker": marker,
        "cached": True,
        "profile": "log",
        "dropped_items": 0,
    }


def _install_fake_compress(
    mgr: MemoryManager, ccr: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, Any]]:
    """Replace the instance's ``compress_content`` with a pinned-gain
    twin and a call recorder — deterministic threshold legs without
    filter races; the call record proves whether compression RAN."""
    calls: list[dict[str, Any]] = []

    def fake(*a: Any, **kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return ccr

    monkeypatch.setattr(mgr, "compress_content", fake)
    return calls


# ── the knobs ─────────────────────────────────────────────────────────────────


class TestNoGainKnobs:
    def test_defaults(self) -> None:
        settings = Settings()
        assert settings.hooks.min_output_chars == 2_048
        assert settings.hooks.min_reduction_pct == 10.0

    def test_enum_extension_born_final(self) -> None:
        # The slug rides the born-final B1.2 enum; the signal reason
        # domain closes OVER the skip enum, so the B1.3 reconcile
        # triage map admits it with no further plumbing.
        assert "no_gain" in CODEMODE_SKIP_REASONS
        assert "no_gain" in CODEMODE_CHANNEL_REASON_KEYS


# ── the LOWER BOUND leg ───────────────────────────────────────────────────────


class TestLowerBoundLeg:
    def test_below_floor_skips_before_compression(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The cheap pre-check: the compress function is provably never
        invoked for an under-floor output."""

        def forbidden(*a: Any, **kw: Any) -> dict[str, Any]:
            raise AssertionError("compression must not be attempted below the floor")

        monkeypatch.setattr(manager, "compress_content", forbidden)
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TINY_OUTPUT,
            auto_compress=True,
        )
        assert result["compressed"] is False
        assert result["skip_reason"] == "no_gain"
        assert result["unscanned"] is True, "the compress_off semantics: raw unscanned passthrough"
        assert result["auto_compress"] is True

    def test_skip_response_carries_no_content_keys(self, manager: MemoryManager) -> None:
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TINY_OUTPUT,
            auto_compress=True,
        )
        assert set(result) == NO_GAIN_KEYS
        for key in ("compressed_text", "marker", "ccr", "action", "output_text"):
            assert key not in result, f"a no_gain skip must not issue {key}"

    def test_typed_event_lands_with_int_seq(self, manager: MemoryManager) -> None:
        dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TINY_OUTPUT,
            auto_compress=True,
        )
        rows = _fallback_rows(manager)
        assert len(rows) == 1
        assert rows[0]["verb"] == "bash"
        assert rows[0]["meta"]["skip_reason"] == "no_gain"
        assert isinstance(rows[0]["meta"]["seq"], int)

    def test_boundary_at_the_floor_compresses(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The bound is strict ``<``: an output EXACTLY at the floor
        attempts compression."""
        calls = _install_fake_compress(manager, _fake_ccr(90.0), monkeypatch)
        assert len(BIG_OUTPUT) >= manager.settings.hooks.min_output_chars
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=BIG_OUTPUT,
            auto_compress=True,
        )
        assert len(calls) == 1
        assert result["compressed_text"].startswith("[compressed:")

    def test_zero_disables_the_bound(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager.settings.hooks.min_output_chars = 0
        calls = _install_fake_compress(manager, _fake_ccr(90.0), monkeypatch)
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TINY_OUTPUT,
            auto_compress=True,
        )
        assert len(calls) == 1, "0 disables the lower bound"
        assert result["compressed"] is True


# ── the GAIN THRESHOLD leg ────────────────────────────────────────────────────


class TestGainThresholdLeg:
    def test_below_threshold_withholds_the_result(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """By-fact-of-result skip: compression RAN, the ≈0-gain result is
        withheld — the window keeps the raw output, no duplicate."""
        calls = _install_fake_compress(manager, _fake_ccr(2.0), monkeypatch)
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=BIG_OUTPUT,
            auto_compress=True,
        )
        assert len(calls) == 1, "the compress ran — the skip is by result"
        assert result["compressed"] is False
        assert result["skip_reason"] == "no_gain"
        assert result["unscanned"] is True
        assert set(result) == NO_GAIN_KEYS
        for key in ("compressed_text", "marker", "ccr", "action"):
            assert key not in result
        rows = _fallback_rows(manager)
        assert len(rows) == 1 and rows[0]["meta"]["skip_reason"] == "no_gain"

    def test_negative_reduction_skips_even_at_zero_threshold(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """min_reduction_pct=0 keeps the expansion guard: a compression
        that made the body BIGGER must never reach the window."""
        manager.settings.hooks.min_reduction_pct = 0.0
        _install_fake_compress(manager, _fake_ccr(-5.0), monkeypatch)
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=BIG_OUTPUT,
            auto_compress=True,
        )
        assert result["skip_reason"] == "no_gain"
        assert "compressed_text" not in result

    def test_boundary_at_the_threshold_passes(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager.settings.hooks.min_reduction_pct = 10.0
        _install_fake_compress(manager, _fake_ccr(10.0), monkeypatch)
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=BIG_OUTPUT,
            auto_compress=True,
        )
        assert result["compressed"] is True
        assert "skip_reason" not in result

    def test_real_compress_cache_row_lands_on_skip(self, manager: MemoryManager) -> None:
        """The REAL compress path with a threshold nothing can meet: the
        skip fires, and the compress's own cache row STAYED (the timeout
        path's accepted background-landing pattern — a later identical
        output hits the cache and pays nothing)."""
        manager.settings.hooks.min_output_chars = 0  # bound off — isolate the threshold leg
        manager.settings.hooks.min_reduction_pct = 99.9
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=BIG_OUTPUT,
            auto_compress=True,
        )
        assert result["skip_reason"] == "no_gain"
        assert "compressed_text" not in result
        cached = (
            manager.sqlite._get_conn()
            .execute("SELECT COUNT(*) AS n FROM ccr_cache")
            .fetchone()["n"]
        )
        assert cached == 1, "the compress ran and its cache row landed"
        assert _fallback_rows(manager)[0]["meta"]["skip_reason"] == "no_gain"


# ── the response contract ─────────────────────────────────────────────────────


class TestResponseContract:
    def test_success_shape_is_unchanged(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Additive contract: the success envelope is exactly the
        pre-B1.5 shape (no unscanned/skip_reason leakage)."""
        _install_fake_compress(manager, _fake_ccr(90.0), monkeypatch)
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=BIG_OUTPUT,
            auto_compress=True,
        )
        assert set(result) == SUCCESS_KEYS
        assert "unscanned" not in result and "skip_reason" not in result

    def test_bound_skip_shape_exact_keys(self, manager: MemoryManager) -> None:
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TINY_OUTPUT,
            auto_compress=True,
        )
        assert set(result) == NO_GAIN_KEYS

    def test_rest_surface_answers_skip_reason_no_gain(self, manager: MemoryManager) -> None:
        """The REST twin carries the same additive contract (the b12
        app-under-test pattern)."""
        api_main._manager = manager
        test_app = FastAPI(title="B15-Hooks-Test", version="0.1.0", lifespan=lifespan)
        for route in app.routes:
            test_app.routes.append(route)
        try:
            with TestClient(test_app) as tc:
                resp = tc.post(
                    "/hooks/post_tool_call",
                    json={
                        "session": SESSION,
                        "project": PROJECT,
                        "agent": AGENT,
                        "tool_name": "bash",
                        "output_text": TINY_OUTPUT,
                        "auto_compress": True,
                    },
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["skip_reason"] == "no_gain"
                assert body["unscanned"] is True
                assert body["compressed"] is False
                assert "compressed_text" not in body
        finally:
            api_main._manager = None

    def test_mcp_surface_answers_skip_reason_no_gain(self, manager: MemoryManager) -> None:
        """The MCP twin rides the same dispatch_hook authority."""
        with patch("vesma.mcp_server.get_manager", return_value=manager):
            result = asyncio.run(
                call_tool(
                    "vesma_hooks",
                    {
                        "action": "post_tool_call",
                        "session": SESSION,
                        "project": PROJECT,
                        "agent": AGENT,
                        "tool_name": "bash",
                        "output_text": TINY_OUTPUT,
                        "auto_compress": True,
                    },
                )
            )
        assert '"skip_reason": "no_gain"' in result[0].text
        assert '"compressed_text"' not in result[0].text


# ── the B1.2 ledger invariants for the new slug ───────────────────────────────


class TestLedgerInvariants:
    def test_seq_monotonic_across_slugs(self, manager: MemoryManager) -> None:
        """The b12 pin, extended: the process-local skip seq stays
        strictly increasing ACROSS slugs (compress_off → no_gain)."""
        dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TINY_OUTPUT,
        )  # auto_compress off → compress_off event
        dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TINY_OUTPUT,
            auto_compress=True,
        )  # below the floor → no_gain event
        slugs = [r["meta"]["skip_reason"] for r in _fallback_rows(manager)]
        seqs = [r["meta"]["seq"] for r in _fallback_rows(manager)]
        assert slugs == ["compress_off", "no_gain"]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)

    def test_new_slug_same_retention_class(self, tmp_path: Path) -> None:
        """Retention invariant: the no_gain row lives in the SAME
        ``codemode_events`` table on the SAME 90-day TTL, and the
        signal body's ``no_gain`` reason count is ADMITTED by the C5
        counter-map gate (the closed domain closes over the enum)."""
        assert RETENTION_DAYS["codemode_events"] == 90
        store = MetricsStore(tmp_path / "metrics.sqlite")
        try:
            conn = store._conn()
            conn.execute(
                "INSERT INTO codemode_events (ts, kind, verb, meta_json) VALUES"
                " (?, 'fallback', 'bash', ?)",
                (
                    time.time() - 91 * 86_400,
                    json.dumps({"skip_reason": "no_gain", "seq": 0}),
                ),
            )
            conn.commit()
            window = store.channel_reconcile_window(since_ts=0.0)
            assert window["reasons"] == {"no_gain": 1}
            # the aged row is swept by the nightly retention pass
            deleted = store.run_retention(now=datetime.now(UTC))
            assert deleted.get("codemode_events", 0) >= 1
            window_after = store.channel_reconcile_window(since_ts=0.0)
            assert window_after["reasons"] == {}
        finally:
            store.close()


# ── the B1.3 n↔m accounting of the no_gain skip ───────────────────────────────


class TestChannelAccounting:
    def test_skip_counts_in_m_and_is_attributed_in_reasons(self, manager: MemoryManager) -> None:
        """One no_gain-skipped call = exactly TWO m-rows (the M10b
        ``tool_call`` diagnostic — codemode.enabled defaults on — plus
        the ``no_gain`` fallback), and the reconcile's triage map
        attributes the slug. Negative drift never alarms — the SAME
        semantics as every existing skip slug (timeout / over_cap)."""
        dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TINY_OUTPUT,
            auto_compress=True,
        )
        summary = manager.run_channel_reconciliation()
        assert summary is not None
        assert summary["m"] == 2
        assert summary["reasons"] == {"no_gain": 1}
        assert summary["verdict"] == "ok"

    def test_client_signal_plus_skip_keeps_the_honest_n(self, manager: MemoryManager) -> None:
        """The wrapper's honest n (one attempt POSTed) against one
        skipped call: drift = n - m is exact and negative, verdict ok —
        no NEW drift semantics introduced by the guard."""
        manager._vitals_store.record_codemode_channel_signal(seq=1, count=1)
        dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TINY_OUTPUT,
            auto_compress=True,
        )
        summary = manager.run_channel_reconciliation()
        assert summary is not None
        assert summary["n"] == 1
        assert summary["m"] == 2
        assert summary["drift"] == summary["n"] - summary["m"] == -1
        assert summary["verdict"] == "ok"
