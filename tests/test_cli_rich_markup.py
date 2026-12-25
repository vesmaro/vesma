"""Pins for the rich markup-swallowing class (QA wave 2026-12-25, B-6/B-16).

B-6: any user-typed field rendered through rich (titles, content snippets,
tags, actor/reason strings) used to lose ``[bracketed]`` segments to markup
processing — a DISPLAY-only defect (store rows stay intact), no error,
exit 0. The pins below assert the bracket segments survive on the fixed
surfaces: the add receipt, the search table, recall output, the delete
preview, the workflow/reown tables and the filter clean_content line.

B-16: the workflow get/set/history, reown and delete panel titles carry a
UUID; the table's auto-computed width (from its narrow columns) used to
fold the title mid-hex. The min_width fix keeps the UUID on one line —
each pin asserts the full ``8-4-4-4-12`` uuid appears verbatim in the
output.

Every test runs through the Typer CliRunner against a sandboxed store
(VESMA_CONFIG + HOME pinned to tmp_path) — no live store is touched.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from vesma.cli._manager import reset_manager
from vesma.cli.main import app

runner = CliRunner()

# The canonical B-6 repro title: a bracketed segment that rich used to
# parse as a markup tag (handoff/vesma-cli-qa-sweep-20261225.md §3 B-6).
BRACKET_TITLE = "[QA-bracket] names=[vesma-recall,vesma-search] test"


def _add_bracket_memory() -> str:
    """Save the canonical bracket-title memory into the sandbox store."""
    result = runner.invoke(
        app,
        [
            "add",
            "-t",
            BRACKET_TITLE,
            "-T",
            "project:richpin,agent:richpin,vesma:learning",
            "Content with marker [compressed: abc123] and [dry-run] tokens.",
        ],
    )
    assert result.exit_code == 0, result.output
    # Extract the minted id from the receipt line "… (<uuid>) → store …".
    return result.output.split("(")[1].split(")")[0].strip()


@pytest.fixture
def sandbox_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point VESMA_CONFIG (and HOME) at a throwaway store per test.

    The VESMA_CONFIG pin is the load-bearing one (the 2026-12-21 lesson:
    HOME alone does not redirect the store); HOME is pinned additionally so
    any HOME-derived path stays inside tmp_path too.
    """
    reset_manager()
    cfg = tmp_path / "vesma.yaml"
    cfg.write_text(
        f"vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        f"  db_name: rich-pin.db\n"
        f"embedding:\n"
        f"  provider: nano\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    yield cfg
    reset_manager()


def test_add_receipt_renders_bracketed_title(sandbox_store: Path) -> None:
    """The add receipt shows the title verbatim — no segment eaten (B-6)."""
    result = runner.invoke(
        app,
        [
            "add",
            "-t",
            BRACKET_TITLE,
            "-T",
            "project:richpin,agent:richpin,vesma:learning",
            "body",
        ],
    )
    assert result.exit_code == 0, result.output
    assert BRACKET_TITLE in result.output


def test_search_table_does_not_swallow_brackets(sandbox_store: Path) -> None:
    """The search table Title cell shows the bracket segments (B-6).

    Pre-fix the cell rendered ``names= test`` — the
    ``[vesma-recall,vesma-search]`` segment vanished silently. Post-fix the
    same segment opens with ``names=[vesma-recall`` (the cell may be
    ellipsis-truncated to the column width — that is honest width
    truncation, not markup swallowing).
    """
    _add_bracket_memory()
    result = runner.invoke(app, ["search", "QA-bracket"])
    assert result.exit_code == 0, result.output
    assert "[QA-bracket]" in result.output
    assert "names=[vesma-recall" in result.output
    # The pre-fix artifact (segment entirely gone) must not return.
    assert "names= test" not in result.output


def test_recall_renders_bracketed_title_and_tags(sandbox_store: Path) -> None:
    """Recall prints the full bracketed title as-is (B-6)."""
    _add_bracket_memory()
    result = runner.invoke(app, ["recall", "--limit", "5"])
    assert result.exit_code == 0, result.output
    assert BRACKET_TITLE in result.output
    assert "project:richpin" in result.output


def test_workflow_get_uuid_title_not_torn(sandbox_store: Path) -> None:
    """The workflow get panel keeps the UUID unbroken on one line (B-16)."""
    mid = _add_bracket_memory()
    result = runner.invoke(app, ["workflow", "get", mid])
    assert result.exit_code == 0, result.output
    assert mid in result.output
    # The uuid rides the same title line as the panel label.
    title_line = next(line for line in result.output.splitlines() if mid in line)
    assert "Workflow —" in title_line


def test_workflow_transition_actor_rendered_and_title_intact(
    sandbox_store: Path,
) -> None:
    """Workflow set: uuid title intact (B-16) + bracketed actor as-is (B-6)."""
    mid = _add_bracket_memory()
    result = runner.invoke(
        app, ["workflow", "set", mid, "--to", "in-progress", "--actor", "qa[leg]"]
    )
    assert result.exit_code == 0, result.output
    assert mid in result.output
    assert "qa[leg]" in result.output


def test_workflow_history_actor_rendered(sandbox_store: Path) -> None:
    """Workflow history renders a bracketed actor verbatim (B-6)."""
    mid = _add_bracket_memory()
    runner.invoke(app, ["workflow", "set", mid, "--to", "in-progress", "--actor", "qa[leg]"])
    result = runner.invoke(app, ["workflow", "history", mid])
    assert result.exit_code == 0, result.output
    assert mid in result.output
    assert "qa[leg]" in result.output


def test_reown_reason_and_title_rendered(sandbox_store: Path) -> None:
    """Reown: uuid panel title intact (B-16) + bracketed reason as-is (B-6)."""
    mid = _add_bracket_memory()
    result = runner.invoke(
        app, ["reown", mid, "--agent", "richpin2", "--reason", "take[over] check"]
    )
    assert result.exit_code == 0, result.output
    assert mid in result.output
    assert "take[over] check" in result.output


def test_delete_preview_renders_bracketed_title(sandbox_store: Path) -> None:
    """The delete preview snippet shows the title verbatim (B-6).

    Interactive path: the typed-id confirmation rides CliRunner input.
    The asserted segment is the swallow-prone one — ``[QA-bracket]``
    (uppercase, hyphen) is not a valid rich tag and renders literally even
    without the fix; ``[vesma-recall,vesma-search]`` (lowercase, comma) is
    the segment that used to vanish.
    """
    mid = _add_bracket_memory()
    result = runner.invoke(app, ["delete", mid], input=f"{mid}\n")
    assert result.exit_code == 0, result.output
    assert "names=[vesma-recall,vesma-search]" in result.output


def test_delete_panel_uuid_not_torn(sandbox_store: Path) -> None:
    """The Deleted panel keeps the UUID unbroken on one line (B-16)."""
    mid = _add_bracket_memory()
    result = runner.invoke(app, ["delete", mid, "--yes"])
    assert result.exit_code == 0, result.output
    assert mid in result.output


def test_filter_clean_content_renders_brackets(sandbox_store: Path) -> None:
    """The filter receipt prints clean_content un-marked (B-6)."""
    mid = _add_bracket_memory()
    result = runner.invoke(app, ["filter", mid])
    assert result.exit_code == 0, result.output
    assert "[compressed: abc123]" in result.output
