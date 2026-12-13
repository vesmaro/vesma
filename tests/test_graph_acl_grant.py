"""Tests for the graph ACL grant/revoke (card 991c7347, owner directive
2026-12-11): the isolated service (uid ≠ 1000) cannot traverse a private
home, so user-tree graphs refused. The grant opens ONLY the traversal
chain — traverse-only (--x) on the ancestors, read (r-x) on the root —
never touches modes, never leaves the invoker's home, never grants the
home itself."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from vesma.codegraph.acl_grant import (
    GrantError,
    apply_grant,
    grant_zones,
    in_container,
    plan_grant,
    resolve_service_uid,
    revoke_grant,
    revoke_zones,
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
        # "--" before the path: a "-"-leading path must never parse as
        # an option (security spot-check pin).
        assert calls[0] == ["setfacl", "-m", "u:954:--x", "--", home]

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
        # Removal takes the NAME-ONLY spec (the permission triad is an
        # invalid -x argument — live-host fact); "--" guards a
        # "-"-leading path (security spot-check pin).
        assert calls[0] == ["setfacl", "-x", "u:954", "--", home]


def test_in_container_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Card 3eb53a62 wave (owner report 2026-12-11): ``/run/host/etc/passwd``
    alone is NOT container evidence — an OSTree host carries ``/run/host``
    too, and the 6.19.0 host misfire ran ``distrobox-host-exec`` ON the
    host because of it. Evidence = env markers + container marker files."""
    # An OSTree host: /run/host/etc/passwd exists, no env, no markers.
    monkeypatch.setattr(
        "vesma.codegraph.acl_grant.os.path.exists", lambda p: p == "/run/host/etc/passwd"
    )
    for var in ("DISTROBOX_ENTER_PATH", "DISTROBOX_ENTER_ENV", "CONTAINER_ID"):
        monkeypatch.delenv(var, raising=False)
    assert in_container() is False

    # A distrobox: the env marker decides, whatever /run/host says.
    monkeypatch.setenv("DISTROBOX_ENTER_PATH", "/x")
    assert in_container() is True
    monkeypatch.delenv("DISTROBOX_ENTER_PATH", raising=False)

    # A plain container: the marker files decide.
    monkeypatch.setattr(
        "vesma.codegraph.acl_grant.os.path.exists", lambda p: p == "/run/.containerenv"
    )
    assert in_container() is True


class TestZoneModel:
    """The zone redesign (owner verdict: «нативно видеть любые проекты»):
    one command per top-level directory; the home --x keystone is shared;
    revoke is multi-zone safe via the state file."""

    @pytest.fixture(autouse=True)
    def _pinned_service_uid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Pin the service uid for every zone-model test: they exercise the
        state file and the setfacl plan, never the machine's passwd. The real
        lookup reads the passwd files — a CI runner carries no ``vesma`` user,
        and the owner's host uid 954 is a fact of one machine, not a contract."""
        monkeypatch.setattr("vesma.codegraph.acl_grant.resolve_service_uid", lambda **_: 954)

    def test_grant_zones_records_state(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _with_home(monkeypatch, tmp_path)
        monkeypatch.setattr(
            "vesma.codegraph.acl_grant._state_path",
            lambda: str(tmp_path / "cfg" / "graph-grants.json"),
        )
        zone = tmp_path / "LABs"
        zone.mkdir()
        calls: list[list[str]] = []
        _stub_setfacl(monkeypatch, calls)
        monkeypatch.setattr("vesma.codegraph.acl_grant.in_container", lambda: False)
        rows = grant_zones([str(zone)], service_user="vesma")
        assert rows and all(r["action"] == "granted" for r in rows)
        state = json.loads((tmp_path / "cfg" / "graph-grants.json").read_text(encoding="utf-8"))
        assert state == {"954": [str(zone.resolve())]}

    def test_revoke_keeps_shared_home_keystone(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _with_home(monkeypatch, tmp_path)
        state_file = tmp_path / "cfg" / "graph-grants.json"
        monkeypatch.setattr("vesma.codegraph.acl_grant._state_path", lambda: str(state_file))
        labs = tmp_path / "LABs"
        work = tmp_path / "WORK"
        labs.mkdir()
        work.mkdir()
        calls: list[list[str]] = []
        _stub_setfacl(monkeypatch, calls)
        monkeypatch.setattr("vesma.codegraph.acl_grant.in_container", lambda: False)
        grant_zones([str(labs), str(work)], service_user="vesma")
        calls.clear()
        rows, remaining = revoke_zones([str(labs)], service_user="vesma")
        # The home --x is LABS's and WORK's shared keystone: LABS's revoke keeps it.
        assert any(r["action"].startswith("kept") for r in rows)
        assert remaining == [str(work.resolve())]
        # Only the zone's own r-x goes (name-only spec); the shared home
        # keystone stays untouched.
        assert calls == [["setfacl", "-x", "u:954", "--", str(labs.resolve())]]
        state = json.loads(state_file.read_text(encoding="utf-8"))
        assert state == {"954": [str(work.resolve())]}

    def test_revoke_last_zone_removes_chain(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _with_home(monkeypatch, tmp_path)
        state_file = tmp_path / "cfg" / "graph-grants.json"
        monkeypatch.setattr("vesma.codegraph.acl_grant._state_path", lambda: str(state_file))
        zone = tmp_path / "LABs"
        zone.mkdir()
        calls: list[list[str]] = []
        _stub_setfacl(monkeypatch, calls)
        monkeypatch.setattr("vesma.codegraph.acl_grant.in_container", lambda: False)
        grant_zones([str(zone)], service_user="vesma")
        calls.clear()
        rows, remaining = revoke_zones([str(zone)], service_user="vesma")
        assert remaining == []
        revoked = [r for r in rows if r["action"] == "revoked"]
        assert len(revoked) == len(rows)  # nothing shared left — the chain goes too
        assert state_file.read_text(encoding="utf-8").strip() == "{}"

    def test_dry_run_leaves_state_untouched(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _with_home(monkeypatch, tmp_path)
        state_file = tmp_path / "cfg" / "graph-grants.json"
        monkeypatch.setattr("vesma.codegraph.acl_grant._state_path", lambda: str(state_file))
        zone = tmp_path / "LABs"
        zone.mkdir()
        calls: list[list[str]] = []
        _stub_setfacl(monkeypatch, calls)
        rows = grant_zones([str(zone)], service_user="vesma", dry_run=True)
        assert all(r["action"] == "dry-run" for r in rows)
        assert calls == []
        assert not state_file.exists()
