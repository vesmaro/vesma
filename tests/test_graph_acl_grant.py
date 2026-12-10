"""Tests for the graph ACL grant/revoke (card 991c7347, owner directive
2026-12-11): the isolated service (uid ≠ 1000) cannot traverse a private
home, so user-tree graphs refused. The grant opens ONLY the traversal
chain — traverse-only (--x) on the ancestors, read (r-x) on the root —
never touches modes, never leaves the invoker's home, never grants the
home itself."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from vesma.codegraph.acl_grant import (
    GrantError,
    apply_grant,
    in_container,
    plan_grant,
    resolve_service_uid,
    revoke_grant,
)


def _with_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """Pin the plan's home: tests must never depend on the machine's
    real passwd home (in this container the real host home is a
    different tree entirely)."""
    home = str(tmp_path.resolve())
    monkeypatch.setattr(
        "vesma.codegraph.acl_grant.resolve_user_home", lambda passwd_path=None: home
    )
    return home


def _stub_setfacl(monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]) -> None:
    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vesma.codegraph.acl_grant.subprocess.run", fake_run)


class TestResolveServiceUid:
    def test_resolves_from_passwd(self, tmp_path: Path) -> None:
        passwd = tmp_path / "passwd"
        passwd.write_text(
            "root:x:0:0:root:/root:/bin/bash\n"
            "vesma:x:954:954:VESMA supervisor:/var/lib/vesma:/usr/sbin/nologin\n",
            encoding="utf-8",
        )
        assert resolve_service_uid(passwd_path=str(passwd)) == 954

    def test_missing_user_refused(self, tmp_path: Path) -> None:
        passwd = tmp_path / "passwd"
        passwd.write_text("root:x:0:0:root:/root:/bin/bash\n", encoding="utf-8")
        with pytest.raises(GrantError, match="not found in passwd"):
            resolve_service_uid(passwd_path=str(passwd))

    def test_unreadable_passwd_falls_through(self, tmp_path: Path) -> None:
        passwd = tmp_path / "passwd"
        passwd.write_text("vesma:x:954:954:x:/h:/bin/false\n", encoding="utf-8")
        passwd.chmod(0o000)
        try:
            with pytest.raises(GrantError, match="not found in passwd"):
                resolve_service_uid(passwd_path=str(passwd))
        finally:
            passwd.chmod(0o644)


class TestPlanGrant:
    def test_plan_chain_and_root(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        home = _with_home(monkeypatch, tmp_path)
        root = tmp_path / "deep" / "tree"
        root.mkdir(parents=True)
        plan = plan_grant(str(root), 954)
        specs = [(e.path, e.spec) for e in plan.entries]
        assert specs[0] == (home, "u:954:--x")
        assert specs[1] == (str(tmp_path.resolve() / "deep"), "u:954:--x")
        assert specs[-1] == (str(root.resolve()), "u:954:r-x")

    def test_direct_child_of_home(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        home = _with_home(monkeypatch, tmp_path)
        root = tmp_path / "tree"
        root.mkdir()
        plan = plan_grant(str(root), 954)
        specs = [(e.path, e.spec) for e in plan.entries]
        assert specs == [(home, "u:954:--x"), (str(root.resolve()), "u:954:r-x")]

    def test_refuses_home_itself(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _with_home(monkeypatch, tmp_path)
        with pytest.raises(GrantError, match="refusing to grant the home itself"):
            plan_grant(str(tmp_path), 954)

    def test_refuses_outside_home(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _with_home(monkeypatch, tmp_path)
        with pytest.raises(GrantError, match="outside your home"):
            plan_grant("/etc", 954)

    def test_refuses_missing_root(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _with_home(monkeypatch, tmp_path)
        with pytest.raises(GrantError, match="does not exist on disk"):
            plan_grant(str(tmp_path / "nope"), 954)

    def test_refuses_relative_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _with_home(monkeypatch, tmp_path)
        with pytest.raises(GrantError, match="absolute path"):
            plan_grant("relative/path", 954)


class TestExecutor:
    def test_apply_grant_records_setfacl_calls(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        home = _with_home(monkeypatch, tmp_path)
        root = tmp_path / "tree"
        root.mkdir()
        plan = plan_grant(str(root), 954)
        calls: list[list[str]] = []
        _stub_setfacl(monkeypatch, calls)
        monkeypatch.setattr("vesma.codegraph.acl_grant.in_container", lambda: False)
        rows = apply_grant(plan)
        assert [r["action"] for r in rows] == ["granted", "granted"]
        assert calls[0] == ["setfacl", "-m", "u:954:--x", home]

    def test_container_runs_via_host_exec(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _with_home(monkeypatch, tmp_path)
        root = tmp_path / "tree"
        root.mkdir()
        plan = plan_grant(str(root), 954)
        calls: list[list[str]] = []
        _stub_setfacl(monkeypatch, calls)
        monkeypatch.setattr("vesma.codegraph.acl_grant.in_container", lambda: True)
        apply_grant(plan)
        assert calls[0][:3] == ["distrobox-host-exec", "--", "setfacl"]

    def test_setfacl_failure_refused(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _with_home(monkeypatch, tmp_path)
        root = tmp_path / "tree"
        root.mkdir()
        plan = plan_grant(str(root), 954)
        monkeypatch.setattr(
            "vesma.codegraph.acl_grant.subprocess.run",
            lambda argv, **k: SimpleNamespace(returncode=2, stdout="", stderr="boom"),
        )
        with pytest.raises(GrantError, match="setfacl failed"):
            apply_grant(plan)

    def test_dry_run_touches_nothing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _with_home(monkeypatch, tmp_path)
        root = tmp_path / "tree"
        root.mkdir()
        plan = plan_grant(str(root), 954)
        calls: list[list[str]] = []
        _stub_setfacl(monkeypatch, calls)
        rows = apply_grant(plan, dry_run=True)
        assert calls == []
        assert all(r["action"] == "dry-run" for r in rows)

    def test_revoke_removes_the_same_entries(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        home = _with_home(monkeypatch, tmp_path)
        root = tmp_path / "tree"
        root.mkdir()
        plan = plan_grant(str(root), 954)
        calls: list[list[str]] = []
        _stub_setfacl(monkeypatch, calls)
        monkeypatch.setattr("vesma.codegraph.acl_grant.in_container", lambda: False)
        rows = revoke_grant(plan)
        assert [r["action"] for r in rows] == ["revoked", "revoked"]
        assert calls[0] == ["setfacl", "-x", "u:954:--x", home]


def test_in_container_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "vesma.codegraph.acl_grant.os.path.exists", lambda p: p == "/run/host/etc/passwd"
    )
    assert in_container() is True
    monkeypatch.setattr("vesma.codegraph.acl_grant.os.path.exists", lambda p: False)
    monkeypatch.delenv("DISTROBOX_ENTER_PATH", raising=False)
    assert in_container() is False
