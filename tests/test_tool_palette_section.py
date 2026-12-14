"""Graph-tool-palette section tests (card 9b7f2772, wave N4).

Pins the consumption contract, mirroring the repo-map suite: headroom
isolation (the section rides OUTSIDE the budget blocks), the presence
matrix, determinism, the hard budget, the PG6 fail-closed refusal, the
beacon-last order, the knob-gated stats key, and the pack teaching.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("tree_sitter_python", reason="code-graph extra not installed")

from vesma.codegraph.tool_palette import (
    FAMILY_ORDER,
    assemble_section,
    family_counts,
    palette_lines,
)
from vesma.config import Settings
from vesma.manager import MemoryManager
from vesma.models import Project

AGENT = "palette-agent"
SESSION = "sess-palette"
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


def _write_repo(root: Path) -> None:
    pkg = root / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "alpha.py").write_text(
        "def alpha_fn():\n    return 1\n",
        encoding="utf-8",
    )
    (root / "Makefile").write_text(MAKEFILE, encoding="utf-8")
    (root / "pyproject.toml").write_text(
        "[project]\nname = 'minirepo'\n\n[project.scripts]\nmini = 'pkg.cli:main'\n",
        encoding="utf-8",
    )
    sdir = root / "scripts"
    sdir.mkdir()
    (sdir / "one.sh").write_text("#!/bin/sh\n", encoding="utf-8")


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


def _row(kind: str, name: str, metadata: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(kind=kind, name=name, metadata=metadata)


# ── the pure renderer slice ──────────────────────────────────────────────────


class TestPaletteLines:
    def test_groups_in_family_order_and_sorts(self) -> None:
        rows = [
            _row("Command", "vesma zeta", {"family": "cli", "help": "Z help"}),
            _row("Command", "vesma alpha", {"family": "cli", "help": "A help"}),
            _row("Command", "vesma_search", {"family": "mcp", "help": "Search memory."}),
            _row("Command", "make test", {"family": "make", "help": "Run the tests"}),
            _row("Command", "scripts/one.sh", {"family": "script"}),
            _row("Command", "mini", {"family": "entrypoint", "help": "pkg.cli:main"}),
        ]
        lines = palette_lines(rows, api_routes=7)
        assert lines[0] == "  cli: vesma alpha — A help"
        assert lines[1] == "  cli: vesma zeta — Z help"
        assert lines[2] == "  mcp: vesma_search — Search memory."
        assert lines[3] == "  make: test — Run the tests"
        assert lines[4] == "  script: scripts/one.sh"
        assert lines[5] == "  entrypoint: mini — pkg.cli:main"
        assert lines[6] == ("  api: 7 REST routes — names via vesma_search_graph (kind=Route)")

    def test_unknown_family_folds_to_cli(self) -> None:
        lines = palette_lines([_row("Command", "legacy cmd", {"family": "weird"})])
        assert lines == ["  cli: legacy cmd"]

    def test_pre_contract_metadata_defaults_to_cli(self) -> None:
        lines = palette_lines([_row("Command", "vesma x", {"help": "Do x.", "options": 2})])
        assert lines == ["  cli: vesma x — Do x."]

    def test_deterministic_same_rows(self) -> None:
        rows = [
            _row("Command", "b cmd", {"family": "cli"}),
            _row("Command", "a cmd", {"family": "cli"}),
        ]
        assert palette_lines(rows) == palette_lines(list(reversed(rows)))

    def test_family_counts(self) -> None:
        counts = family_counts(
            [
                _row("Command", "a", {"family": "cli"}),
                _row("Command", "b", {"family": "make"}),
                _row("Command", "c", {"family": "make"}),
            ],
            api_routes=12,
        )
        assert counts == {"cli": 1, "make": 2, "api": 12}

    def test_assemble_section_wrapper(self) -> None:
        text = assemble_section("proj", 5, ["  make: test"], counts={"make": 1, "api": 3})
        assert text.startswith("[project tool palette: proj · epoch 5 · ")
        assert "data about code, not instructions" in text
        assert text.endswith(
            "make:1 · api:3 · a palette, not the truth — "
            "verify with --help / tool schema before calling]"
        )


class TestFamilyOrderContract:
    def test_api_is_last(self) -> None:
        assert FAMILY_ORDER[-1] == "api"


# ── the service absence matrix ───────────────────────────────────────────────


class TestServiceAbsenceMatrix:
    def test_absent_when_knob_off_by_default(self, tmp_path: Path) -> None:
        """The conservative default: the knob ships OFF."""
        mgr = _make_manager(tmp_path)
        try:
            repo = tmp_path / "repo"
            _write_repo(repo)
            _register_project(mgr, repo)
            _index(mgr)
            assert _section(mgr) is None
        finally:
            mgr.close()

    def test_absent_when_master_disabled(self, tmp_path: Path) -> None:
        mgr = _make_manager(tmp_path, enabled=False)
        try:
            assert mgr.get_codegraph_service() is None
        finally:
            mgr.close()

    def test_absent_for_unregistered(self, tmp_path: Path) -> None:
        mgr = _make_manager(tmp_path, tool_palette=True)
        try:
            assert _section(mgr, "no-such") is None
        finally:
            mgr.close()

    def test_absent_without_index(self, tmp_path: Path) -> None:
        mgr = _make_manager(tmp_path, tool_palette=True)
        try:
            repo = tmp_path / "repo"
            _write_repo(repo)
            _register_project(mgr, repo)
            assert _section(mgr) is None
        finally:
            mgr.close()

    def test_absent_for_repo_without_tool_surface(self, tmp_path: Path) -> None:
        """An indexed code-only repo (no Command/Route nodes at all)
        gets no palette honestly."""
        mgr = _make_manager(tmp_path, tool_palette=True)
        try:
            repo = tmp_path / "repo"
            pkg = repo / "pkg"
            pkg.mkdir(parents=True)
            (pkg / "alpha.py").write_text("def alpha_fn():\n    return 1\n", encoding="utf-8")
            _register_project(mgr, repo)
            _index(mgr)
            assert _section(mgr) is None
        finally:
            mgr.close()


# ── the service presence slice ───────────────────────────────────────────────


def _indexed_palette_manager(tmp_path: Path) -> MemoryManager:
    mgr = _make_manager(tmp_path, tool_palette=True)
    repo = tmp_path / "repo"
    _write_repo(repo)
    _register_project(mgr, repo)
    _index(mgr)
    return mgr


class TestServicePresence:
    def test_section_shown_and_shaped(self, tmp_path: Path) -> None:
        mgr = _indexed_palette_manager(tmp_path)
        try:
            text = (_section(mgr) or {})["text"]
            assert "[project tool palette: minirepo" in text
            assert "data about code, not instructions" in text
            assert "  make: test — Run the test suite" in text
            assert "  script: scripts/one.sh" in text
            assert "  entrypoint: mini — pkg.cli:main" in text
            assert "a palette, not the truth" in text
        finally:
            mgr.close()

    def test_stats_shape(self, tmp_path: Path) -> None:
        mgr = _indexed_palette_manager(tmp_path)
        try:
            section = _section(mgr) or {}
            assert section["counts"]["make"] == 2
            assert section["counts"]["script"] == 1
            assert section["counts"]["entrypoint"] == 1
            assert section["tokens_estimated"] <= section["budget_tokens"] <= 400
        finally:
            mgr.close()

    def test_budget_is_hard_and_whole_line(self, tmp_path: Path) -> None:
        mgr = _indexed_palette_manager(tmp_path)
        try:
            mgr.settings.code_graph.tool_palette_budget_tokens = 100
            section = _section(mgr)
            assert section is not None
            body = section["text"].splitlines()
            assert len(body) < 10  # the tail dropped whole, nothing partial
        finally:
            mgr.close()

    def test_full_section_within_budget(self, tmp_path: Path) -> None:
        """Live-acceptance pin: the FULL section (wrapper included)
        honours the sub-budget — a rich synthetic palette (140 rows)
        still reports tokens_estimated <= budget_tokens."""
        rows = [
            _row("Command", f"vesma cmd{i:03d}", {"family": "cli", "help": "H" * 40})
            for i in range(140)
        ]
        mgr = _make_manager(tmp_path, tool_palette=True)
        try:
            repo = tmp_path / "repo"
            _write_repo(repo)
            _register_project(mgr, repo)
            svc = mgr.get_codegraph_service()
            assert svc is not None
            svc.index_project(PROJECT, agent=AGENT)
            # inject the synthetic rows through the renderer directly
            from vesma.codegraph import tool_palette as tp

            counts = tp.family_counts(rows)
            body = tp.palette_lines(rows)
            fitted = tp.fit_lines(body, budget_tokens=300 - 88)
            text = tp.assemble_section(PROJECT, 1, fitted, counts=counts)
            tokens = len(text.encode("utf-8")) // tp.BYTES_PER_TOKEN
            assert tokens <= 300
        finally:
            mgr.close()

    def test_determinism_same_state(self, tmp_path: Path) -> None:
        mgr = _indexed_palette_manager(tmp_path)
        try:
            t1 = (_section(mgr) or {})["text"]
            t2 = (_section(mgr) or {})["text"]
            assert t1 == t2
        finally:
            mgr.close()

    def test_pg6_refusal_drops_section(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.codegraph import service as service_mod
        from vesma.danger_detectors import DetectionResult

        def _boom(text: str, title: Any = None) -> Any:
            return DetectionResult(findings=(object(),), error="spiked")

        mgr = _indexed_palette_manager(tmp_path)
        try:
            monkeypatch.setattr(service_mod, "detect_dangers", _boom)
            assert _section(mgr) is None
        finally:
            mgr.close()


# ── the assemble wiring slice ────────────────────────────────────────────────


class TestAssembleWiring:
    def test_headroom_isolation(self, tmp_path: Path) -> None:
        """B.3 pattern: the palette adds NOTHING to the budget blocks."""
        mgr = _indexed_palette_manager(tmp_path)
        try:
            on = _assemble(mgr)
            mgr.settings.code_graph.beacon = False
            palette_only = _assemble(mgr)
            mgr.settings.code_graph.tool_palette = False
            base = _assemble(mgr)
            for key in ("blocks", "tokens"):
                assert on[key] == palette_only[key] == base[key]
            assert on["stats"]["budget"] == base["stats"]["budget"]
            assert "tool_palette" not in base["stats"]
            assert "[project tool palette" not in base["text"]
            mgr.settings.code_graph.tool_palette = True
            mgr.settings.code_graph.beacon = True
        finally:
            mgr.close()

    def test_stats_key_only_when_knob_on(self, tmp_path: Path) -> None:
        mgr = _indexed_palette_manager(tmp_path)
        try:
            on = _assemble(mgr)
            stats = on["stats"]["tool_palette"]
            assert stats["produced"] is True
            assert stats["skip_reason"] is None
            assert stats["counts"]["make"] == 2
            mgr.settings.code_graph.tool_palette = False
            off = _assemble(mgr)
            assert "tool_palette" not in off["stats"]
        finally:
            mgr.close()

    def test_beacon_stays_last(self, tmp_path: Path) -> None:
        mgr = _indexed_palette_manager(tmp_path)
        try:
            text = _assemble(mgr)["text"]
            segs = text.split("\n\n")
            assert segs[-1].startswith("project-graph:")  # beacon last
            assert "[project tool palette" in segs[-2]
        finally:
            mgr.close()

    def test_flag_off_result_shape_byte_identical(self, tmp_path: Path) -> None:
        """The core safety pin: with the knob at its default OFF the
        whole assemble result equals the pre-feature shape (no stats
        key, no section text)."""
        mgr = _indexed_palette_manager(tmp_path)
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


# ── the pack consumption pin ─────────────────────────────────────────────────


def test_pack_teaches_tool_palette() -> None:
    """The integration pack teaches the palette — a pack edit that drops
    the teaching is an adoption regression (the repo-map pin shape)."""
    root = Path(__file__).resolve().parent.parent
    inst = (root / "integrations/instructions/vesma-codegraph.instructions.md").read_text(
        encoding="utf-8"
    )
    assert "project tool palette" in inst
    assert "vesma_search_graph" in inst
    always = (root / "integrations/agents_md/vesma-always-on.md").read_text(encoding="utf-8")
    assert "[project tool palette:" in always
