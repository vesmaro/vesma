"""W1 substrate pins (TL acceptance fix-wave, ArchCom 149def1f card
17912a6a): ``expected_entries`` / ``zone_drift_rows`` are the load-
bearing pair behind the startup re-verify and DR-27 — pinned DIRECTLY
(the re-verify wiring tests stub ``zone_drift_rows``, so the substrate
itself carried no pins).

Pins:
- ``expected_entries`` == ``plan_grant`` on the canonical private-home
  case (the first traversal wall IS the home — identical ``(path,
  spec)`` sequences, the docstring's equivalence claim);
- ``expected_entries`` on a fully world-traversable tree → ``[]``
  (nothing was required, nothing can drift);
- ``expected_entries`` refuses a missing root (``GrantError``) and a
  relative path;
- ``zone_drift_rows`` NEVER invokes ``setfacl`` — the read-only
  invariant: every subprocess argv is a ``getfacl`` probe;
- ``zone_drift_rows`` state mapping: ``granted`` / ``MISSING (ACL
  absent)`` / ``drifted (perm …)`` / ``MISSING (path gone)`` /
  ``unknown (getfacl failed)`` (honest zero: a failed probe is no
  evidence);
- the two ``zone_drift`` prefix spellings agree (``acl_grant``'s
  documented name vs the storage layer's duplicated literal).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from vesma.codegraph import acl_grant
from vesma.codegraph.acl_grant import GrantError, expected_entries, plan_grant, zone_drift_rows
from vesma.storage.code_graph_store import _ZONE_DRIFT_PREFIX

UID = 4242


# ── the canonical private-home tree ──────────────────────────────────────────


def _home_tree(tmp_path: Path) -> tuple[Path, Path]:
    """``tmp/home/wall/repo`` where BOTH ``home`` and ``wall`` deny
    world traversal — ``home`` is the first wall, exactly the shape
    ``plan_grant`` lays for a project inside a private home."""
    home = tmp_path / "home"
    wall = home / "wall"
    repo = wall / "repo"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    os.chmod(home, 0o700)  # the private home IS the first wall
    return home, repo


@pytest.fixture
def outside_world_x(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``tmp_path`` ITSELF and every component ABOVE it look world-
    traversable to the walk, so the FIRST wall lands strictly inside
    the fixture tree (pytest's private basetemp dir is 0700 and —
    being the parent of every fixture path — would otherwise be the
    wall). ``tmp_path``'s children stat for real."""
    real_stat = os.stat
    boundary = str(tmp_path)

    def shaped_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        if str(path).startswith(boundary) and str(path) != boundary:
            return real_stat(path, *args, **kwargs)

        @dataclass
        class _Mode:
            st_mode: int

        return _Mode(st_mode=0o755)

    monkeypatch.setattr(acl_grant.os, "stat", shaped_stat)


# ── expected_entries ≡ plan_grant on the canonical case ─────────────────────


def test_expected_entries_equals_plan_grant_on_private_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outside_world_x: None
) -> None:
    home, repo = _home_tree(tmp_path)
    monkeypatch.setattr(acl_grant, "resolve_user_home", lambda: str(home))
    planned = [(e.path, e.spec) for e in plan_grant(str(repo), UID).entries]
    expected = [(e.path, e.spec) for e in expected_entries(str(repo), UID)]
    assert planned, "plan_grant must lay the canonical chain"
    assert expected == planned  # same wall, same chain, same triads


def test_expected_entries_empty_on_world_traversable_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outside_world_x: None
) -> None:
    """No wall → no required entries: a world-readable tree needs no
    grant, so it can never drift either."""
    monkeypatch.setattr(acl_grant, "resolve_user_home", lambda: str(tmp_path))
    os.chmod(tmp_path, 0o755)
    open_dir = tmp_path / "open"
    repo = open_dir / "repo"
    repo.mkdir(parents=True)
    os.chmod(open_dir, 0o755)
    os.chmod(repo, 0o755)
    assert expected_entries(str(repo), UID) == []


def test_expected_entries_refuses_missing_and_relative(tmp_path: Path) -> None:
    with pytest.raises(GrantError, match="does not exist on disk"):
        expected_entries(str(tmp_path / "vanished"), UID)
    with pytest.raises(GrantError, match="must be an absolute path"):
        expected_entries("relative/path", UID)


# ── zone_drift_rows: read-only invariant + state mapping ────────────────────


class _Proc:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _stub_getfacl(monkeypatch: pytest.MonkeyPatch, answers: dict[str, _Proc]) -> list[list[str]]:
    """Replace ``acl_grant``'s ``subprocess`` with a recorder: one
    scripted answer per probed path, every argv captured."""
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> _Proc:
        calls.append(list(argv))
        probed = argv[-1]
        return answers.get(probed, _Proc())

    monkeypatch.setattr(acl_grant, "subprocess", type("S", (), {"run": staticmethod(fake_run)}))
    return calls


def test_zone_drift_rows_never_invokes_setfacl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outside_world_x: None
) -> None:
    home, repo = _home_tree(tmp_path)
    answers = {str(p): _Proc(stdout=f"user:{UID}:--x\n") for p in (home, home / "wall")}
    calls = _stub_getfacl(monkeypatch, answers)
    rows = zone_drift_rows(str(repo), UID)
    assert rows, "the private-home chain must yield probed entries"
    assert len(calls) == len(rows)
    for argv in calls:
        assert "setfacl" not in argv  # the substrate never mutates ACLs
        assert "getfacl" in argv  # every probe is the read-only one


def test_zone_drift_rows_state_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outside_world_x: None
) -> None:
    home, repo = _home_tree(tmp_path)
    wall = home / "wall"
    answers = {
        str(home): _Proc(stdout=f"user:{UID}:--x\n"),  # exact triad → granted
        str(wall): _Proc(stdout=f"user:{UID}:r--\n"),  # wrong perms → drifted
        str(repo): _Proc(stdout="group::r-x\n"),  # no matching user → ACL absent
    }
    calls = _stub_getfacl(monkeypatch, answers)
    rows = {r["path"]: r["state"] for r in zone_drift_rows(str(repo), UID)}
    assert rows[str(home)] == "granted"
    assert rows[str(wall)] == f"drifted (perm {UID}:r--)" or rows[str(wall)].startswith("drifted")
    assert "ACL absent" in rows[str(repo)]
    # every expected entry was probed once, read-only
    assert len(calls) == len(rows)
    assert all("setfacl" not in argv for argv in calls)


def test_zone_drift_rows_missing_path_and_failed_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outside_world_x: None
) -> None:
    home, repo = _home_tree(tmp_path)
    wall = home / "wall"
    answers = {
        str(home): _Proc(stderr="getfacl: /gone: No such file or directory"),
        str(wall): _Proc(returncode=1, stdout=""),  # getfacl failed → unknown
        str(repo): _Proc(stdout=""),
    }
    _stub_getfacl(monkeypatch, answers)
    rows = {r["path"]: r["state"] for r in zone_drift_rows(str(repo), UID)}
    assert rows[str(home)] == "MISSING (path gone)"
    assert rows[str(wall)] == "unknown (getfacl failed)"
    assert rows[str(repo)] == "MISSING (ACL absent)"


# ── the two ``zone_drift`` prefix spellings agree ────────────────────────────


def test_zone_drift_prefix_spellings_agree() -> None:
    """``storage`` duplicates the prefix literal BY CONTRACT (it never
    imports the codegraph package); a one-sided rename fails loudly."""
    assert f"{acl_grant.ZONE_DRIFT_META_KEY}:" == _ZONE_DRIFT_PREFIX
    from vesma.storage.code_graph_store import zone_drift_key

    assert zone_drift_key("proj") == f"zone_drift:{len('proj')}:proj"
