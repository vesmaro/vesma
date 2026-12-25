"""CLI error-path honesty sweep — pins for the QA sweep 2026-12-25 (leg B).

Every pin answers one QA-report finding; the file:line facts live in
``handoff/vesma-cli-qa-sweep-20261225.md`` (§3 bugs, §5 proposal 3):

* **B-3** — ``ledger close`` on a per-project-disabled ledger answers with
  the typed LedgerDisabledError text, one line, exit 1 — not a traceback.
* **B-4** — ``reindex`` prints ``[failed] <id>: <error>`` per failed row and
  exits 1 when any row failed (healthy reindex keeps exit 0);
  ``rebuild_vector_index`` collects the per-entry reasons.
* **B-7** — the tag-contract error's own example uses a VALID subtype
  (``vesma:learning``), never the legacy ``vesma:note`` — on both the
  ``add`` and the ``ingest file`` surfaces.
* **B-8** — ``search --status bogus`` is a one-line error naming the valid
  values (the ``workflow set --to`` error form), not a ValueError traceback.
* **B-10** — ``search --limit`` must be positive: negatives (SQLite
  ``LIMIT -5`` = "no limit") and 0 are refused as usage errors.
* **B-12** — ``ledger verify`` of a session with ZERO rows exits 1 with a
  ``no ledger rows`` warning — the gate never answers green ``ok rows=0``.
  Semantics documented here: the store keeps no session registry, and a
  flush refuses an empty batch, so rows=0 IS "missing / never flushed /
  purged" — there is no distinguishable "exists but empty" state, and a
  verification gate must not say ok on an empty proof object.
* **B-13** — ``import`` / ``sync import`` print ⚠ (not ✓) as the receipt
  line when the batch carried errors — a failed import no longer opens
  with a success checkmark.
* **UX-3** — ``add`` with a stray dash (extra positional argument, exit 2)
  carries the ``⚠ КОНТЕНТ НЕ СОХРАНЁН`` tail naming the positional form;
  other add usage errors stay tail-free.

Real credentials never appear in this file.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vesma.cli.main import app as cli_app
from vesma.embeddings import EmbeddingProvider
from vesma.manager import MemoryManager
from vesma.models import Memory, MemorySource, MemoryStatus, MemoryType

runner = CliRunner()

PROJECT = "err-honesty-proj"
AGENT = "err-honesty-agent"
SESSION = "sess-honesty-1"

ANCHOR = (
    "Opening snapshot of the honesty-sweep verification session. The "
    "content is deliberately plain so no scanner rule fires on it."
)
DIFF_ONE = "Diff one: the honesty sweep flushed a verification anchor."
DIFF_TWO = "Diff two: the zero-loss gate re-reads the same rows."


@pytest.fixture
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point VESMA_CONFIG at an isolated store and reset the CLI singleton."""
    from vesma.cli._manager import reset_manager

    reset_manager()
    cfg = tmp_path / "vesma.yaml"
    cfg.write_text(
        f"vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        f"  db_name: err-honesty.db\n"
        f"scanner:\n"
        f"  enabled: false\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    yield cfg
    reset_manager()


class _ConstantEmbedder(EmbeddingProvider):
    """Deterministic offline embedder (no ONNX session, no randomness)."""

    @property
    def dimension(self) -> int:
        return 384

    def embed(self, text: str) -> list[float]:
        return [0.1] * 384

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(text) for text in texts]


def _manager(isolated_config: Path) -> MemoryManager:
    """The CLI singleton manager, forced onto the offline embedder."""
    from vesma.cli._manager import get_manager

    mgr = get_manager(str(isolated_config))
    mgr._embedder = _ConstantEmbedder()
    return mgr


def _seed_published(isolated_config: Path, content: str) -> str:
    """Save one PUBLISHED row straight into the store; return its id."""
    mgr = _manager(isolated_config)
    memory = Memory(
        content=content,
        title=content[:40],
        tags=[f"project:{PROJECT}", f"agent:{AGENT}", "vesma:learning"],
        source=MemorySource.CLI,
        memory_type=MemoryType.NOTE,
        status=MemoryStatus.PUBLISHED,
        project=PROJECT,
        agent=AGENT,
    )
    mgr.sqlite.save(memory)
    return memory.id


# ── B-3: close on a disabled project is a clean one-line error ───────────────


class TestCloseOnDisabledProject:
    def test_close_on_disabled_project_short_error_exit_one(self, isolated_config: Path) -> None:
        result_disable = runner.invoke(
            cli_app, ["ledger", "disable", "--project", PROJECT, "--config", str(isolated_config)]
        )
        assert result_disable.exit_code == 0, result_disable.output

        result = runner.invoke(
            cli_app,
            [
                "ledger",
                "close",
                "sess-any",
                "--project",
                PROJECT,
                "--agent",
                AGENT,
                "--config",
                str(isolated_config),
            ],
        )
        assert result.exit_code == 1, result.output
        assert "close refused" in result.output
        assert "disabled" in result.output
        # The remediation hint from the typed exception survives.
        assert "ledger enable" in result.output
        assert "Traceback" not in result.output


# ── B-12: verify distinguishes nothing-to-verify from a clean pass ───────────


class TestLedgerVerifyEmptyProof:
    def test_verify_missing_session_warns_and_exits_one(self, isolated_config: Path) -> None:
        result = runner.invoke(
            cli_app,
            [
                "ledger",
                "verify",
                "sess-never-flushed",
                "--project",
                PROJECT,
                "--config",
                str(isolated_config),
            ],
        )
        assert result.exit_code == 1, result.output
        assert "no ledger rows" in result.output
        # The false-positive receipt is gone for good.
        assert "ok rows=0" not in result.output
        assert "Traceback" not in result.output

    def test_verify_flushed_session_stays_ok(self, isolated_config: Path) -> None:
        mgr = _manager(isolated_config)
        mgr.ledger_flush(
            project=PROJECT,
            agent=AGENT,
            session=SESSION,
            anchor=ANCHOR,
            diffs=[DIFF_ONE, DIFF_TWO],
        )
        result = runner.invoke(
            cli_app,
            ["ledger", "verify", SESSION, "--project", PROJECT, "--config", str(isolated_config)],
        )
        assert result.exit_code == 0, result.output
        assert "ok" in result.output
        assert "rows=3" in result.output

    def test_verify_zero_rows_exits_one_even_after_a_purge(self, isolated_config: Path) -> None:
        # The purge leg of the rows=0 triad: a session that WAS flushed and
        # then purged has no rows either — the same refusal applies (the
        # store keeps no registry, so "purged" and "missing" are one state).
        mgr = _manager(isolated_config)
        mgr.ledger_flush(
            project=PROJECT,
            agent=AGENT,
            session=SESSION,
            anchor=ANCHOR,
            diffs=[DIFF_ONE],
        )
        mgr.ledger_purge(project=PROJECT, session=SESSION)
        result = runner.invoke(
            cli_app,
            ["ledger", "verify", SESSION, "--project", PROJECT, "--config", str(isolated_config)],
        )
        assert result.exit_code == 1, result.output
        assert "no ledger rows" in result.output


# ── B-4: reindex reports reasons and refuses a green exit on failure ─────────


class TestReindexFailureHonesty:
    def test_reindex_failed_rows_carry_reasons_and_exit_one(
        self, isolated_config: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        memory_id = _seed_published(isolated_config, "published row for the broken embedder pin")

        def _broken_upsert(self: object, memory: object) -> None:
            raise RuntimeError("embedder broken (simulated QA B-1)")

        monkeypatch.setattr("vesma.manager.MemoryManager.upsert_embedding", _broken_upsert)
        result = runner.invoke(cli_app, ["reindex", "--config", str(isolated_config)])
        assert result.exit_code == 1, result.output
        assert "failed: 1" in result.output
        assert "[failed]" in result.output
        assert memory_id in result.output
        # The reason text rides the per-entry line (asserted in fragments:
        # the console wraps long lines at the terminal width).
        assert "embedder broken" in result.output

    def test_reindex_healthy_exit_zero(
        self, isolated_config: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_published(isolated_config, "published row for the healthy embedder pin")
        embedded: list[str] = []

        def _working_upsert(self: object, memory: Memory) -> None:
            embedded.append(memory.id)

        monkeypatch.setattr("vesma.manager.MemoryManager.upsert_embedding", _working_upsert)
        result = runner.invoke(cli_app, ["reindex", "--config", str(isolated_config)])
        assert result.exit_code == 0, result.output
        assert "failed: 0" in result.output
        assert "[failed]" not in result.output
        assert len(embedded) == 1

    def test_rebuild_vector_index_collects_per_entry_failures(
        self, isolated_config: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        memory_id = _seed_published(isolated_config, "published row for the manager-level pin")

        def _broken_upsert(self: object, memory: object) -> None:
            raise ValueError("reason text")

        monkeypatch.setattr("vesma.manager.MemoryManager.upsert_embedding", _broken_upsert)
        mgr = _manager(isolated_config)
        report = mgr.rebuild_vector_index(batch_size=10)
        assert report["failed"] == 1
        assert report["failures"] == [{"id": memory_id, "error": "reason text"}]


# ── B-7: the tag-contract example must itself be valid ───────────────────────


class TestTagContractExample:
    def test_add_violation_example_is_a_valid_subtype(self, isolated_config: Path) -> None:
        result = runner.invoke(
            cli_app,
            ["add", "-t", "x", "-T", f"project:{PROJECT},agent:{AGENT},vesma:note", "c"],
        )
        assert result.exit_code == 1
        assert "Tag contract violation" in result.output
        # The EXAMPLE inside the hint must survive its own contract (the
        # offending input tag is echoed separately by the exception text).
        assert "user,vesma:learning" in result.output
        assert "user,vesma:note" not in result.output

    def test_ingest_file_violation_example_is_a_valid_subtype(
        self, isolated_config: Path, tmp_path: Path
    ) -> None:
        source = tmp_path / "note.txt"
        source.write_text("content with no tags provided")
        result = runner.invoke(
            cli_app, ["ingest", "file", str(source), "--config", str(isolated_config)]
        )
        assert result.exit_code == 1
        assert "Tag contract violation" in result.output
        assert "vesma:learning" in result.output
        assert "vesma:note" not in result.output


# ── B-8: --status names the valid values instead of a traceback ──────────────


class TestSearchStatusValidation:
    def test_bogus_status_one_line_error_with_valid_list(self, isolated_config: Path) -> None:
        result = runner.invoke(
            cli_app,
            ["search", "test", "--status", "bogus", "--config", str(isolated_config)],
        )
        assert result.exit_code == 1, result.output
        assert "unknown --status 'bogus'" in result.output
        for valid in ("raw", "processing", "processed", "published", "archived"):
            assert valid in result.output
        assert "Traceback" not in result.output
        assert "MemoryStatus" not in result.output

    def test_valid_status_still_parses(self, isolated_config: Path) -> None:
        result = runner.invoke(
            cli_app,
            ["search", "test", "--status", "raw", "--config", str(isolated_config)],
        )
        assert result.exit_code == 0, result.output + repr(result.exception)


# ── B-10: a non-positive --limit is refused ──────────────────────────────────


class TestSearchLimitValidation:
    @pytest.mark.parametrize("bad_limit", ["-5", "0"])
    def test_non_positive_limit_is_a_usage_error(
        self, isolated_config: Path, bad_limit: str
    ) -> None:
        result = runner.invoke(
            cli_app,
            ["search", "test", "--limit", bad_limit, "--config", str(isolated_config)],
        )
        assert result.exit_code == 2, result.output
        assert "limit must be a positive integer" in result.output
        assert f"got {bad_limit}" in result.output

    def test_limit_one_still_accepted(self, isolated_config: Path) -> None:
        result = runner.invoke(
            cli_app,
            ["search", "test", "--limit", "1", "--config", str(isolated_config)],
        )
        assert result.exit_code == 0, result.output + repr(result.exception)


# ── B-13: a failed import does not open with a success checkmark ─────────────


class TestImportReceiptHonesty:
    def test_import_broken_json_receipt_has_no_checkmark(
        self, isolated_config: Path, tmp_path: Path
    ) -> None:
        broken = tmp_path / "broken.json"
        broken.write_text("not-json{{{")
        result = runner.invoke(cli_app, ["import", str(broken), "--config", str(isolated_config)])
        assert result.exit_code == 1, result.output
        first_line = result.output.splitlines()[0]
        assert "✓" not in first_line
        assert "⚠" in first_line
        assert "with 1 error(s)" in first_line
        assert "✗" in result.output

    def test_sync_import_broken_json_receipt_has_no_checkmark(
        self, isolated_config: Path, tmp_path: Path
    ) -> None:
        broken = tmp_path / "broken-payload.json"
        broken.write_text("not-json{{{")
        result = runner.invoke(
            cli_app, ["sync", "import", str(broken), "--config", str(isolated_config)]
        )
        assert result.exit_code == 1, result.output
        first_line = result.output.splitlines()[0]
        assert "✓" not in first_line
        assert "⚠" in first_line
        assert "with 1 error(s)" in first_line

    def test_clean_import_keeps_the_checkmark(self, isolated_config: Path, tmp_path: Path) -> None:
        import json as json_module

        payload = tmp_path / "clean.json"
        payload.write_text(
            json_module.dumps(
                {
                    "format_version": 3,
                    "memories": [
                        {
                            "id": "clean0000-0000-0000-0000-000000000001",
                            "content": "clean import row",
                            "title": "clean row",
                            "tags": [f"project:{PROJECT}", f"agent:{AGENT}", "vesma:learning"],
                        }
                    ],
                }
            )
        )
        result = runner.invoke(cli_app, ["import", str(payload), "--config", str(isolated_config)])
        assert result.exit_code == 0, result.output + repr(result.exception)
        first_line = result.output.splitlines()[0]
        assert "✓" in first_line


# ── UX-3: the exit-2 add error carries the not-saved tail ────────────────────


class TestAddNotSavedTail:
    def test_extra_dash_call_appends_the_tail(self, isolated_config: Path) -> None:
        result = runner.invoke(
            cli_app,
            ["add", "-t", "x", "-T", f"project:{PROJECT},agent:{AGENT},vesma:learning", "-", "c"],
        )
        assert result.exit_code == 2, result.output
        assert "Got unexpected extra argument" in result.output
        assert "КОНТЕНТ НЕ СОХРАНЁН" in result.output
        # No rich bracket markup in the tail — the literal form survives
        # (asserted in fragments: the panel wraps long lines at the width).
        assert "vesma add" in result.output
        assert "[flags]" in result.output
        assert "'content'" in result.output

    def test_other_add_usage_errors_do_not_carry_the_tail(self, isolated_config: Path) -> None:
        # A different add usage error (bad --source enum) keeps the plain
        # click form — the tail is reserved for the extra-argument case.
        result = runner.invoke(cli_app, ["add", "--source", "bogus", "c"])
        assert result.exit_code == 2, result.output
        assert "Got unexpected extra argument" not in result.output
        assert "КОНТЕНТ НЕ СОХРАНЁН" not in result.output
