"""CLI save receipts must name the concrete store file.

Incident 2026-12-17: harness shells anchor VESMA_CONFIG at a fallback
store while the served store lives elsewhere. An id-only receipt let
sessions believe writes landed in the real store - the "confabulated
receipts" class. The receipt now carries ``-> store <db path>`` so a
wrong-store write is visible at a glance.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from vesma.cli._manager import reset_manager
from vesma.cli.main import app

runner = CliRunner()


@pytest.fixture
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point VESMA_CONFIG at an isolated YAML so the CLI uses tmp_path."""
    reset_manager()
    cfg = tmp_path / "vesma.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: cli-smoke.db\n"
        "embedding:\n"
        "  provider: nano\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    return cfg


def test_add_receipt_names_the_store(isolated_config: Path) -> None:
    result = runner.invoke(
        app,
        [
            "add",
            "receipt identity probe",
            "--tags",
            "project:cli-smoke,agent:cli,vesma:learning",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Saved" in result.output
    assert "store" in result.output
    # Console width detection differs across runners (tty-less CI vs local
    # pty): a long tmp path can wrap mid-token, so normalize newlines before
    # matching the store basename. Robustness-only (CR-087 class A): the
    # assertion still requires the exact name present in the output.
    assert "cli-smoke.db" in result.output.replace("\n", "")
