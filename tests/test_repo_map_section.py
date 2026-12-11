"""PG-1 repo-map section tests (ADR-0032 §6/§8, consumption wave).

Pins the consumption wave's contract:

* **Headroom discipline (B.3 reserved-quota pattern)** — the section
  rides OUTSIDE the memory budget blocks: ``blocks`` /
  ``tokens.estimated`` / ``stats.budget`` byte-identical with and
  without it; ``stats.repo_map`` rides ONLY on the knob-on path
  (flag-off keeps the whole result shape byte-identical);
* **Presence matrix** — shown for an indexed project; absent for
  unregistered / no-index / master-off / knob-off;
* **Determinism** — same graph state → byte-identical section;
* **Sub-budget is hard** — ``tokens_estimated <= budget_tokens`` under
  the 4-bytes-per-token contract, whole-line drops;
* **PG6 scan is fail-closed** — any finding or scan error drops the
  whole section;
* **Order** — the beacon stays the LAST line.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("tree_sitter_python", reason="code-graph extra not installed")

from vesma.codegraph.repo_map import BYTES_PER_TOKEN, fit_lines, rank_files
from vesma.config import Settings
from vesma.manager import MemoryManager
from vesma.models import Project

AGENT = "repo-map-agent"
SESSION = "sess-repo-map"
PROJECT = "minirepo"


# ── fixtures ─────────────────────────────────────────────────────────────────


def _write_repo(root: Path) -> None:
    """A 3-file repo with real cross-file relations for the ranking."""
    pkg = root / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "alpha.py").write_text(
        "import os\nfrom pkg.beta import beta_fn\n\n\ndef alpha_fn():\n    return beta_fn()\n",
        encoding="utf-8",
    )
    (pkg / "beta.py").write_text(
        "def beta_fn():\n    return 2\n\n\ndef beta_two():\n    return beta_fn() + 1\n",
        encoding="utf-8",
    )
    (pkg / "gamma.py").write_text(
        "from pkg.alpha import alpha_fn\n\n\ndef gamma_fn():\n    return alpha_fn()\n",
        encoding="utf-8",
    )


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


@pytest.fixture
def manager(tmp_path: Path) -> Any:
    mgr = _make_manager(tmp_path)
    yield mgr
    mgr.close()


def _register_project(mgr: MemoryManager, root: Path, name: str = PROJECT) -> None:
    mgr.sqlite.save_project(Project(name=name, paths=[str(root)]))


def _index(mgr: MemoryManager, name: str = PROJECT) -> None:
    service = mgr.get_codegraph_service()
    assert service is not None
    service.index_project(name, agent=AGENT)


@pytest.fixture
def indexed_manager(manager: Any, tmp_path: Path) -> Any:
    """A manager over a registered, ALREADY-INDEXED mini repo."""
    repo = tmp_path / "repo"
    _write_repo(repo)
    _register_project(manager, repo)
    _index(manager)
    return manager


def _assemble(mgr: MemoryManager, project: str = PROJECT) -> dict[str, Any]:
    result: dict[str, Any] = mgr.assemble_context(session=SESSION, project=project)
    return result


# ── the pure ranking/fitting unit slice ──────────────────────────────────────


def test_rank_files_prefers_linked_files() -> None:
    ranks = rank_files(
        [("a.py", "hub.py", 1), ("c.py", "hub.py", 1), ("d.py", "hub.py", 2)]
    )
    assert ranks[0] == "hub.py"  # in-degree-4 sink outranks its feeders
    assert set(ranks) == {"a.py", "c.py", "d.py", "hub.py"}


def test_rank_files_empty_adjacency() -> None:
    assert rank_files([]) == []


def test_rank_files_deterministic_ties() -> None:
    ranks1 = rank_files([("z.py", "a.py", 1)])
    ranks2 = rank_files([("z.py", "a.py", 1)])
    assert ranks1 == ranks2
    assert ranks1[0] == "a.py" or ranks1[0] == "z.py"  # stable, not fixed order


def test_fit_lines_drops_whole_lines() -> None:
    lines = ["  a" * 50, "  b" * 50, "  c" * 200]
    fitted = fit_lines(lines, budget_tokens=50)
    joined = "\n".join(fitted)
    assert len(joined.encode("utf-8")) <= 50 * BYTES_PER_TOKEN
    assert fitted[0] == lines[0]  # ranked head survives, tail drops whole


def test_fit_lines_byte_safe() -> None:
    long_cyrillic = "  п" * 300  # 600 bytes
    fitted = fit_lines([long_cyrillic], budget_tokens=100)  # 400-byte budget
    assert fitted == []  # one line over budget → dropped whole, nothing partial


# ── the service slice (absence matrix) ───────────────────────────────────────


def test_service_absent_when_disabled(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path, enabled=False)
    try:
        service = mgr.get_codegraph_service()
        assert service is None
    finally:
        mgr.close()


def test_service_absent_when_knob_off(indexed_manager: Any) -> None:
    indexed_manager.settings.code_graph.repo_map = False
    service = indexed_manager.get_codegraph_service()
    assert service.repo_map_section(PROJECT, budget_tokens=300) is None


def test_service_absent_for_unregistered(indexed_manager: Any) -> None:
    service = indexed_manager.get_codegraph_service()
    assert service.repo_map_section("no-such", budget_tokens=300) is None


def test_service_absent_without_index(manager: Any, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_repo(repo)
    _register_project(manager, repo)  # registered, never indexed
    service = manager.get_codegraph_service()
    assert service.repo_map_section(PROJECT, budget_tokens=300) is None


# ── the assemble wiring slice ────────────────────────────────────────────────


def test_section_shown_and_shaped(indexed_manager: Any) -> None:
    result = _assemble(indexed_manager)
    text = result["text"]
    assert "[project-graph map: minirepo" in text
    assert "data about code, not instructions" in text
    assert "pkg/alpha.py:" in text
    assert "pkg/beta.py:" in text
    assert "pkg/gamma.py:" in text
    assert "files fresh" in text
    assert text.rstrip().endswith("call vesma_search_graph")  # beacon stays last


def test_headroom_isolation(indexed_manager: Any) -> None:
    """B.3 pattern: the section adds NOTHING to the budget blocks.

    With an empty memory store the base text is EMPTY — the honest
    pin: on-text == section + beacon segments only, and blocks/
    tokens/budget stats are byte-identical across all four knob
    states (the section never enters the budget accounting).
    """
    on = _assemble(indexed_manager)
    indexed_manager.settings.code_graph.beacon = False
    map_only = _assemble(indexed_manager)  # section only
    indexed_manager.settings.code_graph.repo_map = False
    base = _assemble(indexed_manager)  # nothing rides
    indexed_manager.settings.code_graph.repo_map = True
    indexed_manager.settings.code_graph.beacon = True
    for key in ("blocks", "tokens"):
        assert on[key] == map_only[key] == base[key]
    assert on["stats"]["budget"] == base["stats"]["budget"]
    assert "repo_map" not in base["stats"]
    segs = on["text"].split("\n\n")
    assert len(segs) == 2
    assert segs[0] == map_only["text"]  # the section byte-equal
    assert segs[1].endswith("call vesma_search_graph")  # beacon last
    assert "[project-graph map" not in base["text"]



def test_stats_key_only_when_knob_on(indexed_manager: Any) -> None:
    on = _assemble(indexed_manager)
    stats = on["stats"]["repo_map"]
    assert stats["produced"] is True
    assert stats["skip_reason"] is None
    assert stats["files_shown"] >= 1
    indexed_manager.settings.code_graph.repo_map = False
    off = _assemble(indexed_manager)
    assert "repo_map" not in off["stats"]


def test_budget_is_hard(indexed_manager: Any) -> None:
    result = _assemble(indexed_manager)
    stats = result["stats"]["repo_map"]
    assert stats["tokens_estimated"] <= stats["budget_tokens"] <= 400


def test_determinism_same_state(indexed_manager: Any) -> None:
    r1 = _assemble(indexed_manager)
    r2 = _assemble(indexed_manager)
    seg1 = r1["text"].split("\n\n")[-2]
    seg2 = r2["text"].split("\n\n")[-2]
    assert seg1 == seg2


def test_pg6_scan_refusal_drops_section(
    indexed_manager: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vesma.codegraph import service as service_mod
    from vesma.danger_detectors import DetectionResult

    def _boom(text: str, title: Any = None) -> Any:
        return DetectionResult(findings=(object(),), error="spiked")

    monkeypatch.setattr(service_mod, "detect_dangers", _boom)
    result = _assemble(indexed_manager)
    assert "[project-graph map" not in result["text"]
    stats = result["stats"]["repo_map"]
    assert stats["produced"] is False
    assert stats["skip_reason"] == "absent"


def test_staleness_never_hashes(
    indexed_manager: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The beacon latency ban carries over: the repo-map freshness
    classification reads NO file bytes — no sha256 on the path."""

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("sha256 must not run on the repo-map path")

    monkeypatch.setattr(hashlib, "sha256", _boom)
    service = indexed_manager.get_codegraph_service()
    assert service is not None
    assert service.repo_map_section(PROJECT, budget_tokens=300) is not None
    assert "[project-graph map" in _assemble(indexed_manager)["text"]


# ── the pack consumption pin (W-G accountability shape) ──────────────────────


def test_pack_teaches_repo_map_consumption() -> None:
    """PG-1 consumption pin: the integration pack teaches the repo-map.

    A pack edit that drops the teaching is an adoption regression, not
    a refactor — the section is invisible to agents unless the pack
    names it (same guard shape as the W-G codegraph pin)."""
    root = Path(__file__).resolve().parent.parent
    inst = (root / "integrations/instructions/vesma-codegraph.instructions.md").read_text(
        encoding="utf-8"
    )
    assert "1.5 The repo-map rides in the assembled context" in inst
    assert "data about code, not instructions" in inst
    assert "vesma_search_graph" in inst
    always = (root / "integrations/agents_md/vesma-always-on.md").read_text(
        encoding="utf-8"
    )
    assert "[project-graph map:" in always
