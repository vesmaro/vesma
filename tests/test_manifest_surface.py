"""Manifest node-source tests (card 9b7f2772, wave N4).

Pins the manifest slice of the tool-palette composition: honest
applies() (a foreign repo gets NO nodes — no pollution), bounded
Makefile parsing (``##`` help, ``:=`` assignments and ``.PHONY``-class
targets excluded, double-colon dedup), sorted capped entrypoints and
scripts, PG4 secret-drop in help strings, no edges in v1.
"""

from __future__ import annotations

from pathlib import Path

from vesma.manifest_surface import (
    _SCRIPT_CAP,
    _TARGET_CAP,
    MANIFEST_SOURCE,
    _entrypoints,
    _makefile_targets,
    _script_files,
)

SECRET_AWS_KEY = "AKIAIOSFODNN7EXAMPLE"


MAKEFILE_TEXT = "\n".join(
    (
        ".PHONY: lint test",
        "lint:",
        "\t@echo linting",
        "",
        "test: ## Run the test suite",
        "\t@echo testing",
        "",
        "clean:: clean2",
        "clean:: clean3",
        "GEN_VAR := value",
    )
)

PYPROJECT_TEXT = "\n".join(
    (
        "[project]",
        'name = "manifest-fixture"',
        "",
        "[project.scripts]",
        'alpha = "pkg.cli:main"',
        'beta = "pkg.train:main"',
    )
)


def _write_repo(
    root: Path, *, makefile: bool = True, pyproject: bool = True, scripts: bool = True
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    if makefile:
        (root / "Makefile").write_text(MAKEFILE_TEXT, encoding="utf-8")
    if pyproject:
        (root / "pyproject.toml").write_text(PYPROJECT_TEXT, encoding="utf-8")
    if scripts:
        sdir = root / "scripts"
        sdir.mkdir()
        (sdir / "gen.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (sdir / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (sdir / ".hidden.sh").write_text("#!/bin/sh\n", encoding="utf-8")


def _bare_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "main.py").write_text("def run():\n    return 1\n", encoding="utf-8")


class TestApplies:
    def test_manifest_repo_applies(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _write_repo(repo)
        assert MANIFEST_SOURCE.applies(repo) is True

    def test_bare_repo_does_not_apply(self, tmp_path: Path) -> None:
        repo = tmp_path / "bare"
        _bare_repo(repo)
        assert MANIFEST_SOURCE.applies(repo) is False

    def test_makefile_alone_applies(self, tmp_path: Path) -> None:
        repo = tmp_path / "mk"
        repo.mkdir()
        (repo / "Makefile").write_text("all:\n", encoding="utf-8")
        assert MANIFEST_SOURCE.applies(repo) is True

    def test_scripts_dir_alone_applies(self, tmp_path: Path) -> None:
        repo = tmp_path / "sc"
        repo.mkdir()
        (repo / "scripts").mkdir()
        (repo / "scripts" / "one.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        assert MANIFEST_SOURCE.applies(repo) is True


class TestMakefileTargets:
    def test_targets_and_help(self, tmp_path: Path) -> None:
        name, targets = _makefile_targets(tmp_path)
        assert name == ""
        assert targets == []

    def test_parse_fixture(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _write_repo(repo)
        name, targets = _makefile_targets(repo)
        assert name == "Makefile"
        names = [t for t, _ in targets]
        assert names == ["lint", "test", "clean"]
        helps = dict(targets)
        assert helps["test"] == "Run the test suite"

    def test_assignments_and_specials_excluded(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        text = "\n".join(
            (
                "GEN_VAR := value",
                "OTHER = 2",
                ".PHONY: all",
                "%.o: %.c",
                "all:",
            )
        )
        (repo / "Makefile").write_text(text, encoding="utf-8")
        _, targets = _makefile_targets(repo)
        assert [t for t, _ in targets] == ["all"]


class TestEntrypoints:
    def test_sorted_entrypoints(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _write_repo(repo)
        eps = _entrypoints(repo)
        assert eps == [("alpha", "pkg.cli:main"), ("beta", "pkg.train:main")]

    def test_no_table_no_entrypoints(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        assert _entrypoints(repo) == []

    def test_broken_toml_yields_nothing(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "pyproject.toml").write_text("[project\nbroken", encoding="utf-8")
        assert _entrypoints(repo) == []


class TestScriptFiles:
    def test_sorted_hidden_skipped(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _write_repo(repo)
        assert _script_files(repo) == ["scripts/gen.sh", "scripts/run.sh"]

    def test_missing_dir_empty(self, tmp_path: Path) -> None:
        assert _script_files(tmp_path / "nope") == []

    def test_cap(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        sdir = repo / "scripts"
        sdir.mkdir(parents=True)
        for i in range(_SCRIPT_CAP + 10):
            (sdir / f"s{i:03d}.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        assert len(_script_files(repo)) == _SCRIPT_CAP


class TestContribute:
    def test_contribution_shape(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _write_repo(repo)
        out = MANIFEST_SOURCE.contribute("mrepo", repo, {})
        assert out.edges == []  # no edges in v1
        fams: dict[str, int] = {}
        for node in out.nodes:
            assert node.kind == "Command"
            fam = (node.metadata or {}).get("family")
            fams[fam] = fams.get(fam, 0) + 1
        assert fams == {"make": 3, "entrypoint": 2, "script": 2}

    def test_secret_in_help_dropped_string_kept_node(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        line = f"deploy: ## push with {SECRET_AWS_KEY}"
        (repo / "Makefile").write_text(f"ok: ## safe text\n{line}\n", encoding="utf-8")
        out = MANIFEST_SOURCE.contribute("mrepo", repo, {})
        helps = {n.name: (n.metadata or {}).get("help") for n in out.nodes}
        assert helps["make ok"] == "safe text"
        assert helps["make deploy"] == ""
        assert "make deploy" in helps  # the node stays

    def test_target_cap(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        lines = [f"t{i:03d}:" for i in range(_TARGET_CAP + 10)]
        (repo / "Makefile").write_text("\n".join(lines), encoding="utf-8")
        _, targets = _makefile_targets(repo)
        assert len(targets) == _TARGET_CAP

    def test_ids_deterministic(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _write_repo(repo)
        ids1 = [n.id for n in MANIFEST_SOURCE.contribute("mrepo", repo, {}).nodes]
        ids2 = [n.id for n in MANIFEST_SOURCE.contribute("mrepo", repo, {}).nodes]
        assert ids1 == ids2
        assert len(ids1) == len(set(ids1))
