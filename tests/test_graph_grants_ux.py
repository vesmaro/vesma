"""Tests for the grants UX wave (owner directive 2026-12-11): the grant
works NATIVELY on the host (the OSTree ``/run/host`` misfire fixed), the
issued grants are LISTABLE with live getfacl verification, the CLI
prints CANONICAL paths (a grant made through a box-home symlink shows
the granted paths, not the raw arguments), and config-load-time
diagnostics land in the log FILE instead of the terminal."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from vesma.codegraph.acl_grant import _load_zones, _state_path, in_container, list_grants

runner = CliRunner()


def _with_host_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """Pin resolve_user_home to a tmp "host home" — the canonical journal
    then lands there, never in a real home."""
    home = str(tmp_path.resolve())
    monkeypatch.setattr(
        "vesma.codegraph.acl_grant.resolve_user_home", lambda passwd_path=None: home
    )
    return home


class TestHostNativeGrant:
    def test_ostree_host_is_not_a_container(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The 6.19.0 misfire: ``/run/host/etc/passwd`` exists on the
        OSTree host, no container markers — the host run must be NATIVE
        (local argv, no distrobox-host-exec)."""
        monkeypatch.setattr(
            "vesma.codegraph.acl_grant.os.path.exists",
            lambda p: p == "/run/host/etc/passwd",
        )
        for var in ("DISTROBOX_ENTER_PATH", "DISTROBOX_ENTER_ENV", "CONTAINER_ID"):
            monkeypatch.delenv(var, raising=False)
        assert in_container() is False

    def test_env_markers_still_mean_container(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("vesma.codegraph.acl_grant.os.path.exists", lambda p: False)
        for var in ("DISTROBOX_ENTER_PATH", "DISTROBOX_ENTER_ENV", "CONTAINER_ID"):
            monkeypatch.setenv(var, "1")
            assert in_container() is True
            monkeypatch.delenv(var, raising=False)

    def test_marker_files_still_mean_container(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DISTROBOX_ENTER_PATH", "")
        monkeypatch.setattr(
            "vesma.codegraph.acl_grant.os.path.exists",
            lambda p: p in ("/run/.containerenv", "/.dockerenv"),
        )
        assert in_container() is True


class TestCanonicalJournal:
    def test_state_path_follows_the_host_home(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A grant made from a BOX and a list made from the HOST must see
        the same journal — it lives under the resolved host home, not
        under the invoking process's ``$HOME``."""
        host_home = _with_host_home(monkeypatch, tmp_path)
        monkeypatch.setenv("HOME", "/some/box/home")
        assert _state_path() == str(Path(host_home) / ".config" / "vesma" / "graph-grants.json")

    def test_load_zones_merges_the_legacy_journal(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        host_home = _with_host_home(monkeypatch, tmp_path)
        # The legacy glob scans the REAL home's distrobox boxes — pin the
        # scan root to tmp so the machine's real journals stay out.
        monkeypatch.setattr("vesma.codegraph.acl_grant.Path.home", lambda: tmp_path)
        canonical = Path(host_home) / ".config" / "vesma" / "graph-grants.json"
        canonical.parent.mkdir(parents=True)
        canonical.write_text(json.dumps({"954": ["/h/LABs"]}), encoding="utf-8")
        # A legacy box journal: the 6.19.0 per-box placement.
        legacy_dir = tmp_path / ".distrobox" / "ubuntu" / "home" / ".config" / "vesma"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "graph-grants.json").write_text(
            json.dumps({"954": ["/h/WORK"]}), encoding="utf-8"
        )
        monkeypatch.setattr(
            "vesma.codegraph.acl_grant.os.path.expanduser",
            lambda p: str(legacy_dir / "graph-grants.json"),
        )
        assert _load_zones() == {954: ["/h/LABs", "/h/WORK"]}


class TestListGrants:
    def test_rows_reflect_live_state(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        home = _with_host_home(monkeypatch, tmp_path)
        monkeypatch.setattr(
            "vesma.codegraph.acl_grant.resolve_service_uid", lambda service_user="vesma": 954
        )
        monkeypatch.setattr(
            "vesma.codegraph.acl_grant._load_zones",
            lambda: {954: ["/h/LABs", "/h/WORK", "/h/GONE"]},
        )

        def fake_run(argv, **kwargs):
            path = argv[-1]
            if path == home:
                payload = "user:vesma:--x\n"
            elif path == "/h/LABs":
                payload = "user:vesma:r-x\n"
            elif path == "/h/WORK":
                payload = "user:vesma:rwx\n"  # drifted by other means
            else:
                return SimpleNamespace(returncode=1, stdout="", stderr="getfacl error")
            return SimpleNamespace(returncode=0, stdout=payload, stderr="")

        monkeypatch.setattr("vesma.codegraph.acl_grant.subprocess.run", fake_run)
        result = list_grants()
        assert result["uid"] == 954
        assert result["home"] == {"path": home, "spec": "u:954:--x", "state": "granted"}
        zones = {row["path"]: row["state"] for row in result["zones"]}
        assert zones["/h/LABs"] == "granted"
        assert zones["/h/WORK"] == "drifted (perm rwx)"
        assert zones["/h/GONE"] == "unknown (getfacl failed)"


class TestCliSurface:
    def _invoke(self, args: list[str]) -> Any:
        from vesma.cli.main import app

        return runner.invoke(app, args)

    def test_grants_list_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        canned = {
            "uid": 954,
            "home": {"path": "/h", "spec": "u:954:--x", "state": "granted"},
            "zones": [{"path": "/h/LABs", "spec": "u:954:r-x", "state": "granted"}],
        }
        monkeypatch.setattr(
            "vesma.codegraph.acl_grant.list_grants", lambda service_user="vesma": canned
        )
        result = self._invoke(["graph", "grants", "list", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == canned

    def test_grants_list_text_mentions_empty_journal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "vesma.codegraph.acl_grant.list_grants",
            lambda service_user="vesma": {
                "uid": 954,
                "home": {"path": "/h", "spec": "u:954:--x", "state": "MISSING (ACL absent)"},
                "zones": [],
            },
        )
        result = self._invoke(["graph", "grants", "list"])
        assert result.exit_code == 0, result.output
        assert "no zones recorded" in result.output

    def test_grant_prints_canonical_zones_and_revert(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from rich.console import Console

        from vesma.cli import graph_cmd

        monkeypatch.setattr(graph_cmd, "console", Console(width=500))
        home = str(tmp_path.resolve())
        zone_arg = str(tmp_path / "link-name")  # the RAW argument (a symlink)
        canonical = f"{home}/LABs"

        def fake_grant_zones(roots, service_user="vesma", dry_run=False):
            return [
                {"path": home, "spec": "u:954:--x", "action": "granted"},
                {"path": canonical, "spec": "u:954:r-x", "action": "granted"},
            ]

        monkeypatch.setattr("vesma.codegraph.acl_grant.grant_zones", fake_grant_zones)
        monkeypatch.setattr("vesma.codegraph.acl_grant._zone_key", lambda root: canonical)
        result = self._invoke(["graph", "grant", zone_arg])
        assert result.exit_code == 0, result.output
        assert f"zones (as granted, canonical): {canonical}" in result.output
        assert f"revert: vesma graph revoke {canonical}" in result.output
        assert zone_arg not in result.output  # the raw argument never drives the report


class TestEarlyDiagnosticsSink:
    def test_config_load_warnings_land_in_the_file(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The mTLS pinning hint fires at config-load time (before any
        command configures logging) and used to reach the terminal via
        logging's lastResort stderr fallback. With the early sink it must
        land in the log FILE and keep the terminal clean."""
        from vesma.logging_setup import attach_early_diagnostics_sink

        monkeypatch.setenv("HOME", str(tmp_path))
        attach_early_diagnostics_sink()
        logging.getLogger("vesma.test_probe").warning("the-pin-hint-marker")
        captured = capsys.readouterr()
        assert "the-pin-hint-marker" not in captured.err
        assert "the-pin-hint-marker" not in captured.out
        log_file = tmp_path / ".vesma" / "logs" / "vesma.log"
        assert "the-pin-hint-marker" in log_file.read_text(encoding="utf-8")

    def test_setup_logging_removes_the_sink(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from vesma.logging_setup import (
            _EarlyDiagnosticsSink,
            attach_early_diagnostics_sink,
            setup_logging,
        )

        monkeypatch.setenv("HOME", str(tmp_path))
        attach_early_diagnostics_sink()
        sink = [
            h for h in logging.getLogger("vesma").handlers if isinstance(h, _EarlyDiagnosticsSink)
        ]
        assert len(sink) == 1
        setup_logging(_settings_with(tmp_path))
        leftover = [
            h for h in logging.getLogger("vesma").handlers if isinstance(h, _EarlyDiagnosticsSink)
        ]
        assert leftover == []


def _settings_with(tmp_path: Path) -> Any:
    from vesma.config import LoggingConfig, Settings

    return Settings(logging=LoggingConfig(log_file=tmp_path / "vesma.log"))
