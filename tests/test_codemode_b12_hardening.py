"""ADR-0053 B1.2 — boundary hardening: typed skip events + unscanned mark.

Pinned here (the ADR's §Контролы B — «молчаливый fail-open не акцептируем»):

* C5 gate — the ``skip_reason`` / ``seq`` meta extension on
  ``codemode_events``: the born-final enum domain
  (:data:`vesma.metrics.schema.CODEMODE_SKIP_REASONS`) and the int-only
  ``seq``; anything outside is REFUSED (fail-closed allowlist).
* The ``post_tool_call`` boundary — every channel skip writes a typed
  ``kind='fallback'`` ledger event (``over_cap`` / ``compress_off`` /
  ``timeout``) AND, when raw output reaches the caller, the response
  carries ``unscanned: true``. A raw passthrough with neither the mark
  nor the event is forbidden.
* The synchronous compression budget — ``hooks.post_tool_call_deadline_ms``
  (default 300 ms, 0 disables; per-call ``deadline_ms`` overrides): an
  over-budget compress returns the raw output, never stalls, never raises.
* The CCR issuance masking — a masked issuance (``redactions > 0``,
  not refused) writes the ``scan_masked`` event; a REFUSED issuance
  writes none (nothing was issued).
* The verb-ledger refusal differentiation (B1.0 finding fix) — a REFUSED
  ``vesma_retrieve`` MCP call lands ``status='error'`` in
  ``verb_metrics`` (the born-final CHECK admits no 'refused' status —
  live-sidecar CHECK widening is forbidden), a clean retrieval stays
  'ok'.

All secrets below are obviously fake EXAMPLE-style values built from
the detector's own pattern catalogue (src/vesma/secrets_detector.py);
real credentials never appear in this file.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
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
from vesma.mcp_server import _dispatch, call_tool
from vesma.metrics.schema import (
    CODEMODE_META_ALLOWLIST,
    CODEMODE_SKIP_REASONS,
    validate_codemode_meta,
)

# Fake (EXAMPLE-style) secret from the detector's own aws-key regex:
# AKIA + 16 chars of [0-9A-Z].
FAKE_AWS_KEY = "AKIAEXAMPLEABCDEFGH1"

PROJECT = "b12-proj"
AGENT = "b12-agent"
SESSION = "b12-session"

TOOL_OUTPUT = "structured tool output " * 40  # > min_size_chars (100)


def _settings(
    tmp: Path,
    *,
    hooks: dict[str, Any] | None = None,
    **ccr: Any,
) -> Settings:
    # The B1.2 suite pins the PRE-B1.5 contracts, so the no-gain guard
    # knobs are disabled here (B1.5 pins its own defaults and legs in
    # tests/test_codemode_b15_no_gain.py).
    base_hooks: dict[str, Any] = {
        "auto_compress": False,
        "min_output_chars": 0,
        "min_reduction_pct": 0.0,
    }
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


@pytest.fixture
def refuse_manager() -> Iterator[MemoryManager]:
    """Manager with ``ccr.retrieve_refuse_on_secret`` ON."""
    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = MemoryManager(_settings(Path(tmpdir), retrieve_refuse_on_secret=True))
        yield mgr
        mgr.close()


@contextmanager
def patch_get_manager(mgr: MemoryManager) -> Iterator[None]:
    """Point the MCP module's ``get_manager`` at a test manager (the
    test_native_heartbeat pattern) so ``call_tool`` drives the isolated
    store — including its own verb ledger."""
    with patch("vesma.mcp_server.get_manager", return_value=mgr):
        yield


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


def _verb_rows(mgr: MemoryManager, verb: str) -> list[dict[str, Any]]:
    rows = (
        mgr._vitals_store._conn()
        .execute(
            "SELECT surface, verb, status FROM verb_metrics WHERE verb=? ORDER BY id",
            (verb,),
        )
        .fetchall()
    )
    return [dict(row) for row in rows]


def _secret_log() -> str:
    return (
        f"2026-12-04 deploy log: boot ok; credentials {FAKE_AWS_KEY} rotated by ci; tail noise " * 3
    )


def _slow_compress(mgr: MemoryManager, delay: float, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the instance's ``compress_content`` with a slow twin —
    makes the deadline timebox deterministic without wall-clock races."""
    real_compress = mgr.compress_content

    def slow(*a: Any, **kw: Any) -> dict[str, Any]:
        time.sleep(delay)
        return real_compress(*a, **kw)

    monkeypatch.setattr(mgr, "compress_content", slow)


# ── C5 gate: the skip_reason / seq meta extension ─────────────────────────────


class TestC5SkipMetaGate:
    def test_allowlist_extension(self) -> None:
        assert {"skip_reason", "seq"} <= CODEMODE_META_ALLOWLIST

    def test_skip_reason_enum_closed_set(self) -> None:
        # B1.5 added ``no_gain`` (the compression gain below the hooks
        # threshold/floor — the born-final enum grows once per wave).
        assert set(CODEMODE_SKIP_REASONS) == {
            "transport_error",
            "timeout",
            "over_cap",
            "scan_masked",
            "compress_off",
            "no_gain",
        }

    def test_every_enum_slug_accepted(self) -> None:
        for slug in CODEMODE_SKIP_REASONS:
            assert validate_codemode_meta({"skip_reason": slug}) == {"skip_reason": slug}

    def test_unknown_skip_slug_refused(self) -> None:
        assert validate_codemode_meta({"skip_reason": "bogus"}) is None
        assert validate_codemode_meta({"skip_reason": ""}) is None
        assert validate_codemode_meta({"skip_reason": 42}) is None

    def test_seq_is_int_only(self) -> None:
        assert validate_codemode_meta({"seq": 7}) == {"seq": 7}
        # the tokens_est strictness: strings, bools, negatives, overflow
        assert validate_codemode_meta({"seq": "7"}) is None
        assert validate_codemode_meta({"seq": True}) is None
        assert validate_codemode_meta({"seq": -1}) is None
        assert validate_codemode_meta({"seq": 10**10}) is None

    def test_combined_skip_meta_passes(self) -> None:
        assert validate_codemode_meta({"skip_reason": "timeout", "seq": 3}) == {
            "skip_reason": "timeout",
            "seq": 3,
        }


# ── post_tool_call: the typed skip events + the unscanned mark ────────────────


class TestHookSkipEvents:
    def test_compress_off_event_and_unscanned_mark(self, manager: MemoryManager) -> None:
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
        )
        # The raw passthrough is LOUD: the unscanned mark + the typed slug.
        assert result["unscanned"] is True
        assert result["skip_reason"] == "compress_off"
        assert result["compressed"] is False
        assert "compressed_text" not in result
        rows = _fallback_rows(manager)
        assert len(rows) == 1
        assert rows[0]["verb"] == "bash"
        assert rows[0]["meta"]["skip_reason"] == "compress_off"
        assert isinstance(rows[0]["meta"]["seq"], int)

    def test_compress_success_is_not_a_skip(self, manager: MemoryManager) -> None:
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
            auto_compress=True,
            # The pin is the EVENT MECHANICS (a successful intercept is not
            # a skip), not the 300 ms default budget — that budget assumes
            # RAM-speed temp storage, and a disk-backed basetemp (or a
            # loaded machine) legitimately exceeds it. Give the call an
            # explicit generous deadline so the mechanics pin stays
            # environment-independent (cascade wave-1 fix round).
            deadline_ms=10_000,
        )
        assert result["compressed"] is True
        assert "unscanned" not in result, "a successful intercept is not a skip"
        assert "skip_reason" not in result
        assert _fallback_rows(manager) == []

    def test_over_cap_event_skips_compression_not_scan(self, manager: MemoryManager) -> None:
        manager.settings.hooks.max_output_chars = 100
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT + "overflow",
            auto_compress=True,
        )
        # ADR-0053 §Контролы B п.2: the call does NOT fail — compression
        # is skipped, the scan runs, the typed event is written.
        assert result["skip_reason"] == "over_cap"
        assert result["compressed"] is False
        assert "unscanned" not in result, "the over-cap output WAS scanned"
        assert result["output_text"] == TOOL_OUTPUT + "overflow"
        rows = _fallback_rows(manager)
        assert len(rows) == 1
        assert rows[0]["meta"]["skip_reason"] == "over_cap"
        # nothing reached the cache (the surviving W3 F3 store protection)
        cached = (
            manager.sqlite._get_conn().execute("SELECT COUNT(*) AS n FROM ccr_cache").fetchone()
        )
        assert cached["n"] == 0

    def test_over_cap_scan_catches_secret_masks_and_journals(self, manager: MemoryManager) -> None:
        """The ADR's over-cap leg: a big output carrying a secret is
        MASKED (never rejected, never issued raw), and BOTH typed events
        land — over_cap (compression skipped) + scan_masked (the masked
        issuance)."""
        manager.settings.hooks.max_output_chars = 100
        oversized_secret = (_secret_log() + " tail padding ") * 6
        assert len(oversized_secret) > 100
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=oversized_secret,
            auto_compress=True,
        )
        assert result["compressed"] is False
        assert result["skip_reason"] == "over_cap"
        assert "unscanned" not in result
        assert FAKE_AWS_KEY not in result["output_text"], "the raw secret must not be issued"
        assert result["output_text"] != oversized_secret, "the masked copy is issued"
        assert result["redactions"] >= 1
        assert "aws-key" in result["redacted_patterns"]
        slugs = [r["meta"]["skip_reason"] for r in _fallback_rows(manager)]
        assert slugs == ["over_cap", "scan_masked"]
        masked_row = next(
            r for r in _fallback_rows(manager) if r["meta"]["skip_reason"] == "scan_masked"
        )
        assert masked_row["verb"] == "bash"
        assert masked_row["scan_redactions"] == result["redactions"]
        cached = (
            manager.sqlite._get_conn().execute("SELECT COUNT(*) AS n FROM ccr_cache").fetchone()
        )
        assert cached["n"] == 0

    def test_over_cap_scan_refusal_issues_no_content(self, refuse_manager: MemoryManager) -> None:
        """Refuse mode + over-cap: fail-closed — the refused shape with NO
        content, no scan_masked event (nothing was issued); the over_cap
        event still proves the compression skip."""
        refuse_manager.settings.hooks.max_output_chars = 100
        oversized_secret = (_secret_log() + " tail padding ") * 6
        result = dispatch_hook(
            refuse_manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=oversized_secret,
            auto_compress=True,
        )
        assert result["refused"] is True
        assert result["skip_reason"] == "over_cap"
        assert "output_text" not in result
        assert result["redactions"] >= 1
        slugs = [r["meta"]["skip_reason"] for r in _fallback_rows(refuse_manager)]
        assert slugs == ["over_cap"]

    def test_timeout_returns_raw_unscanned_never_raises(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _slow_compress(manager, 0.2, monkeypatch)
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
            auto_compress=True,
            deadline_ms=1,
        )
        # Fail-open but LOUD: raw unscanned passthrough, call not failed.
        assert result["compressed"] is False
        assert result["unscanned"] is True
        assert result["skip_reason"] == "timeout"
        assert "compressed_text" not in result
        assert "did not complete" in result["note"]
        assert "NOT scanned" in result["note"]
        rows = _fallback_rows(manager)
        assert len(rows) == 1
        assert rows[0]["meta"]["skip_reason"] == "timeout"
        assert rows[0]["verb"] == "bash"

    def test_deadline_ms_zero_disables_the_timebox(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _slow_compress(manager, 0.05, monkeypatch)
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
            auto_compress=True,
            deadline_ms=0,
        )
        assert result["compressed"] is True
        assert "unscanned" not in result
        assert _fallback_rows(manager) == []

    def test_deadline_boundary_guard(self, manager: MemoryManager) -> None:
        for bad in (-1, "x", True, ["1"]):
            with pytest.raises(ValueError, match="deadline_ms"):
                dispatch_hook(
                    manager,
                    action="post_tool_call",
                    session=SESSION,
                    project=PROJECT,
                    agent=AGENT,
                    tool_name="bash",
                    output_text=TOOL_OUTPUT,
                    auto_compress=True,
                    deadline_ms=bad,  # type: ignore[arg-type]
                )

    def test_skip_events_carry_monotonic_seq_across_slugs(self, manager: MemoryManager) -> None:
        manager.settings.hooks.max_output_chars = 100
        over = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
            auto_compress=True,
        )
        assert over["skip_reason"] == "over_cap"
        manager.settings.hooks.max_output_chars = 1_048_576
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
        )
        assert result["unscanned"] is True
        rows = _fallback_rows(manager)
        assert [r["meta"]["skip_reason"] for r in rows] == ["over_cap", "compress_off"]
        seqs = [r["meta"]["seq"] for r in rows]
        assert seqs[1] == seqs[0] + 1, "the process-local skip sequence is monotonic"


# ── the synchronous budget knob ───────────────────────────────────────────────


class TestDeadlineKnob:
    def test_default_300(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = _settings(Path(tmpdir))
            assert settings.hooks.post_tool_call_deadline_ms == 300

    def test_knob_overridable_and_zero_disables(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = _settings(Path(tmpdir), hooks={"post_tool_call_deadline_ms": 0})
            assert settings.hooks.post_tool_call_deadline_ms == 0
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = _settings(Path(tmpdir), hooks={"post_tool_call_deadline_ms": 5000})
            assert settings.hooks.post_tool_call_deadline_ms == 5000

    def test_knob_applies_when_per_call_arg_absent(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The B1.1 harness wiring never passes the per-call arg — the
        knob is the operative budget on the automation channel."""
        manager.settings.hooks.post_tool_call_deadline_ms = 1
        _slow_compress(manager, 0.2, monkeypatch)
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
            auto_compress=True,
        )
        assert result["skip_reason"] == "timeout"
        assert result["unscanned"] is True

    def test_per_call_arg_overrides_the_knob(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager.settings.hooks.post_tool_call_deadline_ms = 1
        _slow_compress(manager, 0.05, monkeypatch)
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
            auto_compress=True,
            deadline_ms=0,  # explicit 0 wins over the knob's 1ms
        )
        assert result["compressed"] is True
        assert "unscanned" not in result


# ── the CCR issuance masking event (scan_masked) ──────────────────────────────


class TestScanMaskedEvent:
    def test_masked_original_writes_scan_masked_event(self, manager: MemoryManager) -> None:
        text = _secret_log()
        h = manager.compress_content(text, profile="log")["hash"]

        result = manager.retrieve_content(h)

        assert result["found"] is True
        assert "refused" not in result
        assert result["redactions"] >= 1
        assert FAKE_AWS_KEY not in result["original"]
        rows = [r for r in _fallback_rows(manager) if r["meta"].get("skip_reason") == "scan_masked"]
        assert len(rows) == 1
        assert rows[0]["verb"] == "vesma_retrieve"
        assert rows[0]["scan_redactions"] == result["redactions"]

    def test_clean_retrieve_writes_no_skip_event(self, manager: MemoryManager) -> None:
        text = "clean deploy log: boot ok, no credentials here " * 5
        h = manager.compress_content(text, profile="log")["hash"]

        result = manager.retrieve_content(h)

        assert result["found"] is True
        assert result["redactions"] == 0
        assert _fallback_rows(manager) == []

    def test_refused_retrieve_writes_no_scan_masked_event(
        self, refuse_manager: MemoryManager
    ) -> None:
        """Refuse ≠ masked issuance: nothing went out, no skip event."""
        text = _secret_log()
        h = refuse_manager.compress_content(text, profile="log")["hash"]

        result = refuse_manager.retrieve_content(h)

        assert result["found"] is True
        assert result["refused"] is True
        assert "original" not in result
        assert _fallback_rows(refuse_manager) == []


# ── the verb-ledger refusal differentiation (B1.0 finding fix) ────────────────


class TestRefusedVerbStatus:
    def test_refused_retrieve_lands_error_status(self, refuse_manager: MemoryManager) -> None:
        text = _secret_log()
        h = refuse_manager.compress_content(text, profile="log")["hash"]

        with patch_get_manager(refuse_manager):
            result = asyncio.run(call_tool("vesma_retrieve", {"hash": h}))
        assert '"refused": true' in result[0].text

        rows = _verb_rows(refuse_manager, "vesma_retrieve")
        assert rows and rows[-1]["status"] == "error"
        assert rows[-1]["surface"] == "mcp"

    def test_clean_retrieve_keeps_ok_status(self, refuse_manager: MemoryManager) -> None:
        text = "clean deploy log: boot ok, nothing secret " * 5
        h = refuse_manager.compress_content(text, profile="log")["hash"]

        with patch_get_manager(refuse_manager):
            asyncio.run(call_tool("vesma_retrieve", {"hash": h}))

        rows = _verb_rows(refuse_manager, "vesma_retrieve")
        assert rows and rows[-1]["status"] == "ok"

    def test_flag_does_not_bleed_across_calls(self, refuse_manager: MemoryManager) -> None:
        """The refused flag is task-scoped: a refused call followed by a
        clean one must not poison the second call's verb row."""
        secret_h = refuse_manager.compress_content(_secret_log(), profile="log")["hash"]
        clean_h = refuse_manager.compress_content("plain body " * 20, profile="log")["hash"]

        with patch_get_manager(refuse_manager):
            asyncio.run(call_tool("vesma_retrieve", {"hash": secret_h}))
            asyncio.run(call_tool("vesma_retrieve", {"hash": clean_h}))

        rows = _verb_rows(refuse_manager, "vesma_retrieve")
        assert [r["status"] for r in rows] == ["error", "ok"]


# ── surface wiring: MCP guard + REST field ────────────────────────────────────


class TestSurfaceWiring:
    def test_mcp_deadline_guard_rejects_non_number(self, manager: MemoryManager) -> None:
        result = asyncio.run(
            _dispatch(
                "vesma_hooks",
                {
                    "action": "post_tool_call",
                    "session": SESSION,
                    "project": PROJECT,
                    "agent": AGENT,
                    "tool_name": "bash",
                    "output_text": TOOL_OUTPUT,
                    "auto_compress": True,
                    "deadline_ms": "300",
                },
            )
        )
        assert result == {"error": "deadline_ms must be a non-negative number when provided"}

    def test_mcp_deadline_guard_rejects_negative(self, manager: MemoryManager) -> None:
        result = asyncio.run(
            _dispatch(
                "vesma_hooks",
                {
                    "action": "post_tool_call",
                    "session": SESSION,
                    "project": PROJECT,
                    "agent": AGENT,
                    "tool_name": "bash",
                    "output_text": TOOL_OUTPUT,
                    "auto_compress": True,
                    "deadline_ms": -5,
                },
            )
        )
        assert result == {"error": "deadline_ms must be a non-negative number when provided"}

    def test_rest_deadline_field_and_unscanned_response(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _slow_compress(manager, 0.2, monkeypatch)
        api_main._manager = manager
        test_app = FastAPI(title="B12-Hooks-Test", version="0.1.0", lifespan=lifespan)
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
                        "output_text": TOOL_OUTPUT,
                        "auto_compress": True,
                        "deadline_ms": 1,
                    },
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["unscanned"] is True
                assert body["skip_reason"] == "timeout"
                # pydantic ge=0: a negative budget is a 422 boundary error
                bad = tc.post(
                    "/hooks/post_tool_call",
                    json={
                        "session": SESSION,
                        "project": PROJECT,
                        "agent": AGENT,
                        "tool_name": "bash",
                        "output_text": TOOL_OUTPUT,
                        "deadline_ms": -5,
                    },
                )
                assert bad.status_code == 422
        finally:
            api_main._manager = None
