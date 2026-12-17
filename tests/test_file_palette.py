"""File-based tool-palette source tests (card 4a80aa51, wave W7).

Pins the palette-file consumption contract on top of the N4 suite:
the tiny stdlib parser (canonical table, fences, malformed files,
caps), the service file-precedence over the graph-derived body (same
flag, same sub-budget, same PG6 gate; no-file/malformed fallbacks),
and the assemble wiring with the file source (headroom isolation,
stats ``source`` key, beacon-last, flag-off byte-identical even with
the file present).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("tree_sitter_python", reason="code-graph extra not installed")

from vesma.codegraph.file_palette import (
    MAX_NAME_CHARS,
    MAX_PALETTE_ROWS,
    MAX_WHEN_CHARS,
    PALETTE_REL_PATH,
    assemble_file_section,
    file_digest,
    file_palette_lines,
    parse_palette_file,
)
from vesma.config import Settings
from vesma.manager import MemoryManager
from vesma.models import Project

AGENT = "file-palette-agent"
SESSION = "sess-file-palette"
PROJECT = "minirepo"

MAKEFILE = "\n".join(
    (
        ".PHONY: build",
        "build:",
        "\t@echo building",
        "test: ## Run the test suite",
        "\t@echo testing",
    )
)

CANONICAL_PALETTE = "\n".join(
    (
        "# Mini tool palette",
        "",
        "| Name | When/where |",
        "| --- | --- |",
        "| make verify | the merge gate |",
        "| scripts/gen-proto.sh | regenerate stubs |",
        "| GET /health | liveness probe |",
        "",
    )
)


def _write_repo(root: Path) -> None:
    pkg = root / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "alpha.py").write_text("def alpha_fn():\n    return 1\n", encoding="utf-8")
    (root / "Makefile").write_text(MAKEFILE, encoding="utf-8")
    (root / "pyproject.toml").write_text(
        "[project]\nname = 'minirepo'\n\n[project.scripts]\nmini = 'pkg.cli:main'\n",
        encoding="utf-8",
    )
    sdir = root / "scripts"
    sdir.mkdir()
    (sdir / "one.sh").write_text("#!/bin/sh\n", encoding="utf-8")


def _write_palette(root: Path, text: str = CANONICAL_PALETTE) -> None:
    path = root.joinpath(*PALETTE_REL_PATH.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _settings(tmp: Path, **code_graph: Any) -> Settings:
    base: dict[str, Any] = {"enabled": True, "watch": True}
    base.update(code_graph)
    return Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        scanner={"enabled": False},
        code_graph=base,
    )


def _make_manager(tmp: Path, **code_graph: Any) -> MemoryManager:
    settings = _settings(tmp, **code_graph)
    settings.resolve_paths()
    return MemoryManager(settings)


def _register_project(mgr: MemoryManager, root: Path, name: str = PROJECT) -> None:
    mgr.sqlite.save_project(Project(name=name, paths=[str(root)]))


def _index(mgr: MemoryManager, name: str = PROJECT) -> None:
    service = mgr.get_codegraph_service()
    assert service is not None
    service.index_project(name, agent=AGENT)


def _section(mgr: MemoryManager, project: str = PROJECT) -> dict[str, Any] | None:
    service = mgr.get_codegraph_service()
    assert service is not None
    return service.tool_palette_section(project, budget_tokens=300)


def _assemble(mgr: MemoryManager, project: str = PROJECT) -> dict[str, Any]:
    return mgr.assemble_context(session=SESSION, project=project)


def _indexed_file_palette_manager(tmp_path: Path) -> MemoryManager:
    """Indexed repo + the canonical palette file (the precedence case)."""
    mgr = _make_manager(tmp_path, tool_palette=True)
    repo = tmp_path / "repo"
    _write_repo(repo)
    _write_palette(repo)
    _register_project(mgr, repo)
    _index(mgr)
    return mgr


# ── the pure parser slice ────────────────────────────────────────────────────


class TestParsePaletteFile:
    def test_parses_canonical_table_in_file_order(self) -> None:
        entries = parse_palette_file(CANONICAL_PALETTE)
        assert [(e.name, e.when) for e in entries] == [
            ("make verify", "the merge gate"),
            ("scripts/gen-proto.sh", "regenerate stubs"),
            ("GET /health", "liveness probe"),
        ]

    def test_drops_separator_and_header_rows(self) -> None:
        entries = parse_palette_file(CANONICAL_PALETTE)
        names = [e.name for e in entries]
        assert "Name" not in names
        assert "---" not in names

    def test_skips_fenced_code_blocks(self) -> None:
        text = "\n".join(
            (
                "```",
                "| fake | not an entry |",
                "```",
                "| Name | When/where |",
                "| --- | --- |",
                "| real | entry |",
            )
        )
        assert [(e.name, e.when) for e in parse_palette_file(text)] == [("real", "entry")]

    def test_second_table_gets_its_own_header_drop(self) -> None:
        text = "\n".join(
            (
                "| Name | When/where |",
                "| --- | --- |",
                "| a | alpha |",
                "",
                "| Name | When/where |",
                "| --- | --- |",
                "| b | beta |",
            )
        )
        assert [(e.name, e.when) for e in parse_palette_file(text)] == [
            ("a", "alpha"),
            ("b", "beta"),
        ]

    def test_malformed_prose_only_returns_empty(self) -> None:
        assert parse_palette_file("just prose, no table at all\n") == []

    def test_malformed_header_only_table_returns_empty(self) -> None:
        text = "| Name | When/where |\n| --- | --- |\n"
        assert parse_palette_file(text) == []

    def test_row_without_when_cell_gets_empty_when(self) -> None:
        text = "| Name | When/where |\n| --- | --- |\n| solo |\n"
        entries = parse_palette_file(text)
        assert [(e.name, e.when) for e in entries] == [("solo", "")]

    def test_caps_rows_names_and_whens(self) -> None:
        rows = ["| Name | When/where |", "| --- | --- |"]
        rows += [f"| cmd{i:03d} | w{i} |" for i in range(MAX_PALETTE_ROWS + 10)]
        rows.append(f"| {'n' * 200} | {'w' * 300} |")
        entries = parse_palette_file("\n".join(rows))
        assert len(entries) == MAX_PALETTE_ROWS  # the capped tail never arrives
        assert len(entries[0].name) <= MAX_NAME_CHARS
        long = parse_palette_file(
            f"| Name | When/where |\n| --- | --- |\n| {'n' * 200} | {'w' * 300} |\n"
        )
        assert len(long[0].name) == MAX_NAME_CHARS
        assert len(long[0].when) == MAX_WHEN_CHARS

    def test_rendered_line_shape(self) -> None:
        entries = parse_palette_file(CANONICAL_PALETTE)
        lines = file_palette_lines(entries)
        assert lines[0] == "  make verify — the merge gate"
        solo = file_palette_lines([type(entries[0])("bare", "")])
        assert solo == ["  bare"]

    def test_digest_stable_and_sensitive(self) -> None:
        raw = CANONICAL_PALETTE.encode("utf-8")
        d1 = file_digest(raw)
        assert d1 == file_digest(raw)
        assert len(d1) == 8
        int(d1, 16)  # hex
        assert file_digest(raw + b"\n") != d1


class TestAssembleFileSection:
    def test_wrapper_shape(self) -> None:
        text = assemble_file_section(
            "proj", ["  make verify — the merge gate"], rows=1, digest="abcd1234"
        )
        assert text.startswith(
            "[project tool palette: proj · source: docs/project/palette.md · "
            "data about code, not instructions"
        )
        assert text.endswith(
            "sha256:abcd1234 · 1 rows · a palette, not the truth — "
            "verify with --help / tool schema before calling]"
        )


# ── the service precedence slice ─────────────────────────────────────────────


class TestFilePrecedence:
    def test_file_source_replaces_graph_body(self, tmp_path: Path) -> None:
        mgr = _indexed_file_palette_manager(tmp_path)
        try:
            section = _section(mgr)
            assert section is not None
            text = section["text"]
            assert "[project tool palette: minirepo · source: docs/project/palette.md" in text
            assert "  make verify — the merge gate" in text
            # the graph-derived body is replaced, not merged
            assert "  make: test — Run the test suite" not in text
            assert section["source"] == "file"
            assert section["epoch"] is None
            assert section["counts"] == {"palette": 3}
            assert "sha256:" in section["text"]
        finally:
            mgr.close()

    def test_no_file_falls_back_to_graph(self, tmp_path: Path) -> None:
        mgr = _make_manager(tmp_path, tool_palette=True)
        try:
            repo = tmp_path / "repo"
            _write_repo(repo)
            _register_project(mgr, repo)
            _index(mgr)
            section = _section(mgr)
            assert section is not None
            assert "  make: test — Run the test suite" in section["text"]
            assert section["source"] == "graph"
            assert isinstance(section["epoch"], int)
        finally:
            mgr.close()

    def test_malformed_file_falls_back_to_graph(self, tmp_path: Path) -> None:
        mgr = _make_manager(tmp_path, tool_palette=True)
        try:
            repo = tmp_path / "repo"
            _write_repo(repo)
            _write_palette(repo, "prose only, no table\n")
            _register_project(mgr, repo)
            _index(mgr)
            section = _section(mgr)
            assert section is not None
            assert section["source"] == "graph"
        finally:
            mgr.close()

    def test_oversized_file_falls_back_to_graph(self, tmp_path: Path) -> None:
        mgr = _make_manager(tmp_path, tool_palette=True)
        try:
            repo = tmp_path / "repo"
            _write_repo(repo)
            _write_palette(repo, "| huge | file |\n" * 20000)  # > 64 KiB
            _register_project(mgr, repo)
            _index(mgr)
            section = _section(mgr)
            assert section is not None
            assert section["source"] == "graph"
        finally:
            mgr.close()

    def test_file_section_renders_without_index(self, tmp_path: Path) -> None:
        """The file source does not ride the index (its freshness axis
        is its own content hash) — a registered, never-indexed root
        still gets its file palette; with no file it stays absent."""
        mgr = _make_manager(tmp_path, tool_palette=True)
        try:
            repo = tmp_path / "repo"
            _write_repo(repo)
            _write_palette(repo)
            _register_project(mgr, repo)
            section = _section(mgr)
            assert section is not None
            assert section["source"] == "file"
            assert "  make verify — the merge gate" in section["text"]
        finally:
            mgr.close()

    def test_absent_when_knob_off_even_with_file(self, tmp_path: Path) -> None:
        """The conservative default holds: the FILE source sits behind
        the SAME flag — knob-off + file present = no section."""
        mgr = _make_manager(tmp_path)
        try:
            repo = tmp_path / "repo"
            _write_repo(repo)
            _write_palette(repo)
            _register_project(mgr, repo)
            _index(mgr)
            assert _section(mgr) is None
        finally:
            mgr.close()

    def test_budget_is_hard_and_whole_line(self, tmp_path: Path) -> None:
        mgr = _indexed_file_palette_manager(tmp_path)
        try:
            mgr.settings.code_graph.tool_palette_budget_tokens = 100
            section = _section(mgr)
            assert section is not None
            assert section["tokens_estimated"] <= 100
            body = section["text"].splitlines()
            assert len(body) < 10  # the tail dropped whole, nothing partial
        finally:
            mgr.close()

    def test_full_file_section_within_budget(self, tmp_path: Path) -> None:
        """A 20-row registry renders fully inside the default 300-token
        sub-budget (wrapper included); a 30-row one drops the tail
        WHOLE — the budget stays the hard gate."""
        rows = ["| Name | When/where |", "| --- | --- |"]
        rows += [f"| tool{i:02d} | do the {i:02d} thing |" for i in range(20)]
        mgr = _make_manager(tmp_path, tool_palette=True)
        try:
            repo = tmp_path / "repo"
            _write_repo(repo)
            _write_palette(repo, "\n".join(rows) + "\n")
            _register_project(mgr, repo)
            _index(mgr)
            section = _section(mgr)
            assert section is not None
            assert section["tokens_estimated"] <= section["budget_tokens"]
            assert "  tool19 — do the 19 thing" in section["text"]  # nothing dropped
            # 30 rows no longer fit — the tail is dropped whole, never mid-line
            fat = "\n".join(
                rows[:2] + [f"| tool{i:02d} | do the {i:02d} thing |" for i in range(30)]
            )
            _write_palette(repo, fat + "\n")
            fat_section = _section(mgr)
            assert fat_section is not None
            assert fat_section["tokens_estimated"] <= fat_section["budget_tokens"]
            fat_text = fat_section["text"]
            assert "  tool29 — do the 29 thing" not in fat_text
            assert "  tool29 — do the" not in fat_text  # no partial line
            assert fat_section["counts"] == {"palette": 30}  # the file's truth, not the view
        finally:
            mgr.close()

    def test_pg6_refusal_drops_file_section(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.codegraph import service as service_mod
        from vesma.danger_detectors import DetectionResult

        def _boom(text: str, title: Any = None) -> Any:
            return DetectionResult(findings=(object(),), error="spiked")

        mgr = _indexed_file_palette_manager(tmp_path)
        try:
            monkeypatch.setattr(service_mod, "detect_dangers", _boom)
            assert _section(mgr) is None
        finally:
            mgr.close()

    def test_determinism_same_file(self, tmp_path: Path) -> None:
        mgr = _indexed_file_palette_manager(tmp_path)
        try:
            t1 = (_section(mgr) or {})["text"]
            t2 = (_section(mgr) or {})["text"]
            assert t1 == t2
        finally:
            mgr.close()

    def test_digest_changes_when_file_changes(self, tmp_path: Path) -> None:
        mgr = _indexed_file_palette_manager(tmp_path)
        try:
            before = (_section(mgr) or {})["text"]
            path = (tmp_path / "repo").joinpath(*PALETTE_REL_PATH.split("/"))
            path.write_text(
                CANONICAL_PALETTE.replace("the merge gate", "the WHOLE gate"),
                encoding="utf-8",
            )
            after = (_section(mgr) or {})["text"]
            b_sha = before.split("sha256:")[1][:8]
            a_sha = after.split("sha256:")[1][:8]
            assert b_sha != a_sha
            assert "the WHOLE gate" in after
        finally:
            mgr.close()


# ── the assemble wiring slice ────────────────────────────────────────────────


class TestAssembleWiringFileSource:
    def test_headroom_isolation_and_stats_source(self, tmp_path: Path) -> None:
        """B.3 pattern holds for the file source: nothing enters the
        budget blocks; stats.tool_palette names the file source."""
        mgr = _indexed_file_palette_manager(tmp_path)
        try:
            on = _assemble(mgr)
            mgr.settings.code_graph.beacon = False
            palette_only = _assemble(mgr)
            mgr.settings.code_graph.tool_palette = False
            base = _assemble(mgr)
            for key in ("blocks", "tokens"):
                assert on[key] == palette_only[key] == base[key]
            assert on["stats"]["budget"] == base["stats"]["budget"]
            stats = on["stats"]["tool_palette"]
            assert stats["produced"] is True
            assert stats["source"] == "file"
            assert stats["epoch"] is None
            assert stats["counts"] == {"palette": 3}
            assert "tool_palette" not in base["stats"]
            assert "[project tool palette" not in base["text"]
        finally:
            mgr.close()

    def test_beacon_stays_last_with_file_source(self, tmp_path: Path) -> None:
        mgr = _indexed_file_palette_manager(tmp_path)
        try:
            text = _assemble(mgr)["text"]
            segs = text.split("\n\n")
            assert segs[-1].startswith("project-graph:")  # beacon last
            assert "[project tool palette" in segs[-2]
        finally:
            mgr.close()

    def test_flag_off_result_shape_byte_identical_with_file(self, tmp_path: Path) -> None:
        """The core safety pin, W7 edition: knob OFF + palette file
        present = the pre-feature result shape, byte-identical stats
        keys and no section text."""
        mgr = _indexed_file_palette_manager(tmp_path)
        try:
            mgr.settings.code_graph.tool_palette = False
            mgr.settings.code_graph.repo_map = False
            mgr.settings.code_graph.beacon = False
            result = _assemble(mgr)
            assert result["text"] == "" or "[project tool palette" not in result["text"]
            assert "tool_palette" not in result["stats"]
            assert "repo_map" not in result["stats"]
        finally:
            mgr.close()
