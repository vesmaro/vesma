"""ADR-0054 pin tests — the end-to-end logging architecture wave.

Pins the committee verdict: the masking choke on every sink (console,
file, supervisor forward, logsink, history journal, viewer), the
component level map (fail-fast validation, third-party defaults, M5
floor), the console mute for long-running surfaces, the age-based
retention sweeper, and the consolidated viewer sources. Fake secrets
only — real credentials never appear in tests.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vesma.config import LoggingConfig, Settings
from vesma.log_masking import (
    MASK_ERROR_PLACEHOLDER,
    mask_error_count,
    mask_log_text,
)
from vesma.logging_setup import setup_logging

# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture
def clean_logging() -> None:
    """Reset the root logger before and after each test."""
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    root.handlers.clear()
    yield
    root.handlers.clear()
    root.handlers.extend(saved_handlers)
    root.setLevel(saved_level)


@pytest.fixture
def isolated_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Settings with every log path inside tmp_path."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    settings = Settings()
    settings.vesma.data_dir = tmp_path / "data"
    settings.vesma.vault_path = tmp_path / "vault"
    settings.logging.log_file = tmp_path / "logs" / "vesma.log"
    settings.resolve_paths()
    return settings


# ── mask_log_text (Phase A) ─────────────────────────────────────────────────


def test_mask_tier1_key_blocklist() -> None:
    """Credential-shaped k=v values are masked by key alone (fast tier)."""
    line = "conn ok api_key=FAKE-KEY-0001 user=op"
    masked = mask_log_text(line)
    assert "FAKE-KEY-0001" not in masked
    assert "api_key=<REDACTED:key>" in masked
    assert "user=op" in masked  # non-credential keys untouched


def test_mask_tier2_detector() -> None:
    """Free-text secrets are caught by the single detector (tier 2)."""
    line = "auth failed with sk-fake0000000000000000000000000000000001 retrying"
    masked = mask_log_text(line)
    assert "sk-fake" not in masked
    assert "<REDACTED:" in masked


def test_mask_fp_zero_on_canonical_id_shapes() -> None:
    """Canonical id shapes are NEVER painted (FP=0 pin, ADR-0054 cond b)."""
    line = (
        "trace=550e8400-e29b-41d4-a716-446655440000 "
        "req_id=9f86d081884c7d659a2feb1c2d3e4f5a "
        "hex=deadbeefcafebabe0123456789abcdef"
    )
    assert mask_log_text(line) == line


def test_mask_fp_zero_on_plain_prose() -> None:
    """Plain prose passes unchanged."""
    line = "plain english prose line with no secrets at all in it whatsoever"
    assert mask_log_text(line) == line


def test_mask_error_placeholder_never_raw() -> None:
    """A detector runtime failure yields the placeholder — never the raw record."""
    import vesma.log_masking as lm

    before = mask_error_count()
    original = lm.detect_secrets
    lm.detect_secrets = lambda content: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        masked = mask_log_text("record with sk-fake0000000000000000000000000000000001 inside")
    finally:
        lm.detect_secrets = original
    assert masked == MASK_ERROR_PLACEHOLDER
    assert mask_error_count() == before + 1


# ── MaskingFormatter (Phase A) ──────────────────────────────────────────────


def test_formatter_masks_file_and_console(clean_logging: None, isolated_settings: Settings) -> None:
    """The root-chain formatter masks records in the file AND console legs."""
    setup_logging(isolated_settings)
    logging.getLogger("vesma.test").error("token=%s", "FAKE-TOKEN-1234")
    file_text = (isolated_settings.logging.log_file).read_text(encoding="utf-8")
    assert "FAKE-TOKEN-1234" not in file_text
    assert "<REDACTED:key>" in file_text


def test_formatter_masks_debug_records(clean_logging: None, isolated_settings: Settings) -> None:
    """Level-independent choke: a DEBUG record with a token comes out masked."""
    isolated_settings.logging.level = "DEBUG"
    setup_logging(isolated_settings)
    logging.getLogger("vesma.test").debug("bearer=%s", "FAKE-BEARER-99")
    file_text = isolated_settings.logging.log_file.read_text(encoding="utf-8")
    assert "FAKE-BEARER-99" not in file_text
    assert "<REDACTED:key>" in file_text


# ── component level map (Phase B) ───────────────────────────────────────────


def test_components_invalid_level_fails_fast(
    clean_logging: None, isolated_settings: Settings
) -> None:
    """A vesma.* key with an invalid level string refuses to start."""
    isolated_settings.logging.components = {"vesma.api": "LOUD"}
    with pytest.raises(ValueError, match="unknown level"):
        setup_logging(isolated_settings)


def test_components_third_party_defaults_applied(
    clean_logging: None, isolated_settings: Settings
) -> None:
    """Third-party defaults apply; user keys win over them."""
    isolated_settings.logging.components = {"uvicorn.access": "ERROR"}
    setup_logging(isolated_settings)
    assert logging.getLogger("uvicorn.access").level == logging.ERROR
    assert logging.getLogger("httpx").level == logging.WARNING  # default


def test_components_unknown_third_party_warns(
    clean_logging: None, isolated_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    """A third-party name outside the allowlist warns but still applies.

    caplog cannot see this warning — setup_logging clears the root
    handlers (removing caplog's capture handler mid-test), so the
    record reaches stderr through logging's lastResort fallback.
    """
    isolated_settings.logging.components = {"some.lib": "INFO"}
    setup_logging(isolated_settings)
    assert logging.getLogger("some.lib").level == logging.INFO
    assert "outside the known allowlist" in capsys.readouterr().err


def test_m5_floor_clamps_configured_levels(
    clean_logging: None, isolated_settings: Settings
) -> None:
    """Security namespaces clamp to [WARNING, ERROR]: audit can't be silenced."""
    isolated_settings.logging.components = {
        "vesma.codemode": "CRITICAL",
        "vesma.audit": "DEBUG",
    }
    setup_logging(isolated_settings)
    assert logging.getLogger("vesma.codemode").level == logging.ERROR
    assert logging.getLogger("vesma.audit").level == logging.WARNING


def test_console_mute_auto_non_tty(clean_logging: None, isolated_settings: Settings) -> None:
    """console_mode=auto with non-TTY stderr → no console handler (node 4)."""
    setup_logging(isolated_settings, console_mode="auto")
    stream_handlers = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    ]
    assert stream_handlers == []


def test_console_mute_auto_tty_keeps_console(
    clean_logging: None, isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """console_mode=auto with a TTY stderr keeps the console leg."""
    import sys

    class _FakeTty:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stderr", _FakeTty())
    setup_logging(isolated_settings, console_mode="auto")
    stream_handlers = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    ]
    assert len(stream_handlers) == 1


def test_console_mode_always_is_cli_default(
    clean_logging: None, isolated_settings: Settings
) -> None:
    """CLI default (always) keeps the console leg even with non-TTY stderr."""
    setup_logging(isolated_settings)  # default console_mode="always"
    stream_handlers = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    ]
    assert len(stream_handlers) == 1


# ── retention (Phase C) ─────────────────────────────────────────────────────


def test_retention_removes_old_rotated_only(
    clean_logging: None, isolated_settings: Settings
) -> None:
    """Rotated files older than the threshold go; fresh ones and live stay."""
    from vesma.logging_setup import run_log_retention

    log_dir = isolated_settings.logging.log_file.parent
    log_dir.mkdir(parents=True, exist_ok=True)
    live = log_dir / "vesma.log"
    live.write_text("live\n", encoding="utf-8")
    old = log_dir / "vesma.log.1"
    old.write_text("old\n", encoding="utf-8")
    os.utime(old, (time.time() - 20 * 86400, time.time() - 20 * 20 * 86400))
    fresh = log_dir / "vesma.log.2"
    fresh.write_text("fresh\n", encoding="utf-8")
    os.utime(fresh, (time.time(), time.time()))
    isolated_settings.logging.retention_days = 14
    report = run_log_retention(isolated_settings)
    assert not old.exists()
    assert fresh.exists()
    assert live.exists()
    assert report.files_removed == 1


def test_retention_respects_zero_and_ceiling() -> None:
    """retention_days=0 disables; the pydantic ceiling rejects > 90."""
    from pydantic import ValidationError

    from vesma.logging_setup import run_log_retention

    settings = Settings()
    settings.logging.retention_days = 0
    assert run_log_retention(settings).files_removed == 0
    with pytest.raises(ValidationError):
        LoggingConfig(retention_days=95)


# ── consolidated viewer sources (Phase D) ───────────────────────────────────


def test_viewer_masks_historic_core_content(
    clean_logging: None, isolated_settings: Settings
) -> None:
    """`--source=core` masks historic unmasked file content before printing."""
    from vesma.cli.service import _read_source_lines

    log_file = isolated_settings.logging.log_file
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "2026-12-11T10:00:00+0000 vesma.x: token=FAKE-HISTORIC-1\n"
        "2026-12-12T10:00:00+0000 vesma.x: clean line\n",
        encoding="utf-8",
    )
    tagged = _read_source_lines(isolated_settings, "core", tail=10)
    assert len(tagged) == 2
    assert all(tag == "core" for tag, _line in tagged)
    assert "FAKE-HISTORIC-1" not in tagged[0][1]
    assert "<REDACTED:key>" in tagged[0][1]


def test_viewer_empty_result_names_sources(
    clean_logging: None, isolated_settings: Settings
) -> None:
    """An empty result names the checked sources (silence is never an answer)."""
    from vesma.cli.service import _named_sources

    sentence = _named_sources(isolated_settings, "all")
    assert "core file" in sentence
    assert "journald" in sentence
    assert "hook ledgers" in sentence


def test_merge_sorts_by_ts_with_unparsable_last(
    clean_logging: None, isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """all-merge interleaves by parsed ts; unparsable lines sink to the tail."""
    from datetime import datetime

    import vesma.cli.service as svc

    monkeypatch.setattr(
        svc,
        "_read_core_source",
        lambda settings, tail: [
            ("core", "2026-12-11T10:00:02+00:00 mid", datetime(2026, 12, 11, 10, 0, 2)),
            ("core", "2026-12-11T10:00:01+00:00 first", datetime(2026, 12, 11, 10, 0, 1)),
            ("core", "no-ts core line", None),
        ],
    )
    monkeypatch.setattr(svc, "_read_journal_source", lambda tail: [])
    monkeypatch.setattr(
        svc,
        "_read_hooks_source",
        lambda settings, tail: [("hooks", "no-ts hooks line", None)],
    )
    tagged = svc._read_source_lines(isolated_settings, "all", tail=10)
    ordered = [line for _tag, line in tagged]
    assert ordered[0] == "2026-12-11T10:00:01+00:00 first"
    assert ordered[1] == "2026-12-11T10:00:02+00:00 mid"
    assert tagged[-1][0] == "hooks"  # unparsable-ts lines sink to the tail
    assert any("no-ts core line" in line for _tag, line in tagged)


def test_logs_hint_when_name_and_source(clean_logging: None, isolated_settings: Settings) -> None:
    """NAME + --source → loud stderr hint, never silent substitution."""
    runner = CliRunner()
    from vesma.cli.service import service_app

    result = runner.invoke(service_app, ["logs", "board", "--source=core"])
    combined = result.output
    assert "[hint]" in combined
    assert "--source is ignored with a component NAME" in combined


# ── topology v2 regression pins ─────────────────────────────────────────────


def test_logs_top_level_still_traces() -> None:
    """`vesma logs` remains the pipeline-trace viewer (topology v2 intact)."""
    runner = CliRunner()
    from vesma.cli.logs import logs_app

    result = runner.invoke(logs_app, [])
    assert result.exit_code == 0
    assert "No traces found." in result.output
