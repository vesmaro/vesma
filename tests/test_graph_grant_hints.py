"""W1 grant hint in unreadable-root refusals (ArchCom 149def1f, card
17912a6a, §W1 acceptance 3).

Pins: missing- and unreadable-root refusals are DISTINGUISHABLE (the
missing class never carries the hint — a grant cannot resurrect a
vanished tree); every unreadable-root refusal ends with
``run ``vesma graph grant <root>```` (resolve, register, repoint, the
list row); the RAISED message keeps full paths while the AUDIT row
stays basename-clean — the hint's own path spelling included
(``_refusal_reason`` + ``_ABS_PATH_TOKEN_RE``).
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from vesma.codegraph.service import (
    CodeGraphService,
    GraphConfinementError,
    _refusal_reason,
    grant_hint,
)
from vesma.config import CodeGraphConfig

AGENT = "hint-agent"
PROJECT = "hintproj"

HINT_SUFFIX = "run `vesma graph grant"


# ── stands ───────────────────────────────────────────────────────────────────


@dataclass
class FakeProject:
    id: str
    name: str
    paths: list[str] = field(default_factory=list)
    description: str = ""


class FakeMainStore:
    """Main-DB surface the service needs for registration/resolution."""

    def __init__(self, *projects: FakeProject) -> None:
        self.projects = list(projects)
        self.meta: dict[str, str] = {}

    def get_project(self, project_id: str) -> FakeProject | None:
        return next((p for p in self.projects if p.id == project_id), None)

    def get_project_by_name(self, name: str) -> FakeProject | None:
        return next((p for p in self.projects if p.name == name), None)

    def list_projects(self) -> list[FakeProject]:
        return list(self.projects)

    def save_project(self, project: object) -> None:
        for i, existing in enumerate(self.projects):
            if existing.id == project.id:
                self.projects[i] = project
                return
        self.projects.append(project)

    def delete_project(self, project_id: str) -> bool:
        before = len(self.projects)
        self.projects = [p for p in self.projects if project_id not in (p.id, p.name)]
        return len(self.projects) < before

    def get_meta(self, key: str) -> str | None:
        return self.meta.get(key)

    def set_meta(self, key: str, value: str) -> None:
        self.meta[key] = value


class AuditSpy:
    """Records audit rows without touching the sidecar (signature of
    :meth:`GraphAudit.record`)."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def record(
        self,
        project: str,
        action: str,
        actor: str,
        *,
        session: str | None = None,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.rows.append(
            {
                "project": project,
                "action": action,
                "reason": reason,
                "details": details,
            }
        )


def make_service(tmp_path: Path, root: Path) -> CodeGraphService:
    main = FakeMainStore(FakeProject(id="p-1", name=PROJECT, paths=[str(root)]))
    service = CodeGraphService(
        main,
        tmp_path / "data",
        CodeGraphConfig(enabled=True),  # type: ignore[arg-type]
    )
    service._audit = AuditSpy()
    return service


# ── the traversal wall ───────────────────────────────────────────────────────


@pytest.fixture
def walled_repo(tmp_path: Path) -> tuple[Path, Path]:
    """``wall/repo`` where ``wall`` denies traversal (mode 000): stat of
    anything INSIDE ``wall`` fails EACCES in this process, so
    ``_root_reachability`` honestly reports ``unreadable``. The mode is
    restored on exit so tmp cleanup can descend."""
    wall = tmp_path / "wall"
    repo = wall / "repo"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    os.chmod(wall, 0o000)
    yield wall, repo
    os.chmod(wall, 0o755)


# ── resolve path (registered root became invisible) ─────────────────────────


def test_resolve_missing_refusal_has_no_grant_hint(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    service = make_service(tmp_path, repo)
    shutil.rmtree(repo)  # the tree vanished after registration
    with pytest.raises(GraphConfinementError) as excinfo:
        service.get_graph_schema(project_id=PROJECT, agent=AGENT, session="s1")
    message = str(excinfo.value)
    assert "missing on disk" in message
    assert HINT_SUFFIX not in message  # a grant cannot resurrect a ghost


def test_resolve_unreadable_refusal_carries_grant_hint(
    tmp_path: Path, walled_repo: tuple[Path, Path]
) -> None:
    _wall, repo = walled_repo
    service = make_service(tmp_path, repo)
    with pytest.raises(GraphConfinementError) as excinfo:
        service.get_graph_schema(project_id=PROJECT, agent=AGENT, session="s1")
    message = str(excinfo.value)
    assert "is not readable from the server context" in message
    assert message.rstrip().endswith(grant_hint(str(repo)))
    assert HINT_SUFFIX in message


# ── register path ────────────────────────────────────────────────────────────


def _fresh_service(tmp_path: Path) -> CodeGraphService:
    main = FakeMainStore()
    service = CodeGraphService(
        main,
        tmp_path / "data",
        CodeGraphConfig(enabled=True),  # type: ignore[arg-type]
    )
    service._audit = AuditSpy()
    return service


def test_register_missing_refusal_has_no_grant_hint(tmp_path: Path) -> None:
    service = _fresh_service(tmp_path)
    with pytest.raises(GraphConfinementError) as excinfo:
        service.register_project("newproj", str(tmp_path / "gone"), agent=AGENT, session="s1")
    message = str(excinfo.value)
    assert "does not exist on disk" in message
    assert HINT_SUFFIX not in message


def test_register_unreadable_refusal_carries_grant_hint(
    tmp_path: Path, walled_repo: tuple[Path, Path]
) -> None:
    _wall, repo = walled_repo
    service = _fresh_service(tmp_path)
    with pytest.raises(GraphConfinementError) as excinfo:
        service.register_project("newproj", str(repo), agent=AGENT, session="s1")
    message = str(excinfo.value)
    assert "is not readable from the server context" in message
    assert message.rstrip().endswith(grant_hint(str(repo)))


# ── audit hygiene: the hint's path never rides the audit row ────────────────


def test_repoint_refusal_audits_basename_only(
    tmp_path: Path, walled_repo: tuple[Path, Path]
) -> None:
    """Repointing AT an unreadable new root: the raised message keeps the
    full path (the hint must render), the audit reason keeps none of it."""
    _wall, repo = walled_repo
    good = tmp_path / "good"
    good.mkdir()
    (good / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    service = make_service(tmp_path, good)
    with pytest.raises(GraphConfinementError) as excinfo:
        service.repoint_project(PROJECT, str(repo), agent=AGENT, session="s1")
    message = str(excinfo.value)
    assert HINT_SUFFIX in message
    assert str(repo) in message  # client-facing: the full path renders
    rows = service._audit.rows  # type: ignore[union-attr]
    refused = [r for r in rows if r["action"] == "repoint-refused"]
    assert len(refused) == 1
    reason = refused[0]["reason"]
    assert reason is not None
    for absolute in (str(repo), str(_wall)):
        assert absolute not in reason  # the audit trail stays basename-clean
    assert os.path.basename(str(repo)) in reason  # the collapsed spelling remains


def test_refusal_reason_unit_collapses_hint_paths() -> None:
    """Unit pin: the sanitizer collapses ANY absolute-path spelling in a
    refusal message — including the one the grant hint itself embeds."""
    deep = "/home/abyss/deep/nested/repo"
    exc = GraphConfinementError(
        f"project 'p' registered root {deep!r} is not readable from the server "
        f"context (first blocked path component) — {grant_hint(deep)}"
    )
    reason = _refusal_reason(exc, deep)
    assert deep not in reason
    assert deep in str(exc)  # the raised message itself is untouched
    assert "registered root 'repo' is not readable" in reason
    assert "run `vesma graph grant repo`" in reason


# ── repoint/delete raised messages carry the hint too (TL fix-wave) ──────────


def test_repoint_old_root_unreadable_message_carries_grant_hint(
    tmp_path: Path, walled_repo: tuple[Path, Path]
) -> None:
    """The REGISTERED root turned unreadable and the operator repoints:
    the repoint refusal (raised message, not just the audit reason)
    ends with the grant hint for the OLD root."""
    _wall, repo = walled_repo
    good = tmp_path / "good"
    good.mkdir()
    (good / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    service = make_service(tmp_path, repo)
    with pytest.raises(GraphConfinementError) as excinfo:
        service.repoint_project(PROJECT, str(good), agent=AGENT, session="s1")
    message = str(excinfo.value)
    assert "old root" in message
    assert message.rstrip().endswith(grant_hint(str(repo)))


def test_delete_unreadable_refusal_carries_grant_hint(
    tmp_path: Path, walled_repo: tuple[Path, Path]
) -> None:
    """Deregistering a LIVE-but-unreadable root is refused (ghosthood
    cannot be verified behind a destructive gate): the raised message
    ends with the grant hint and the audit row records delete-refused
    with the unreadability gate."""
    _wall, repo = walled_repo
    service = make_service(tmp_path, repo)
    with pytest.raises(GraphConfinementError) as excinfo:
        service.delete_graph_project(PROJECT, agent=AGENT, session="s1")
    message = str(excinfo.value)
    assert "deregistration refused" in message
    assert message.rstrip().endswith(grant_hint(str(repo)))
    rows = service._audit.rows  # type: ignore[union-attr]
    refused = [r for r in rows if r["action"] == "delete-refused"]
    assert len(refused) == 1
    assert refused[0]["details"] == {
        "ghost": False,
        "gate": "root unreadable from the server context",
    }


# ── the list row carries the hint on the unreadable state only ──────────────


def test_list_row_hint_only_on_unreadable(tmp_path: Path, walled_repo: tuple[Path, Path]) -> None:
    _wall, repo = walled_repo
    good = tmp_path / "good"
    good.mkdir()
    (good / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    service = make_service(tmp_path, good)
    second = FakeProject(id="p-2", name="second", paths=[str(repo)])
    service._main.projects.append(second)  # type: ignore[union-attr]
    payload = service.list_graph_projects(agent=AGENT, session="s1")
    by_name = {row["project"]: row for row in payload["projects"]}
    assert by_name[PROJECT]["root_state"] == "ok"
    assert "root_hint" not in by_name[PROJECT]  # healthy rows: byte-identical
    assert by_name["second"]["root_state"] == "unreadable"
    assert by_name["second"]["root_hint"] == grant_hint(str(repo))
