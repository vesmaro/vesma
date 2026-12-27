"""System-profile installer tests (ADR-0045 rollout wave 2).

Covers the wave's conformance items WITHOUT root via the dest-dir
technique: the whole flow runs against a temp deployment prefix
(:func:`vesma.service.fhs.default_prefix` monkeypatched); ownership is
recorded, not applied (the honest simulation the install-state says so).
The one root-dependent leg (real ownership application) is env-gated:
``VESMA_TEST_SYSTEM_ROOT=1`` AND euid 0.

- SY-01 — the profile stamp; user+system coexistence; DR-14 collision
- SY-02 — the FHS manifest as the single source of paths
- SY-03 — the system tree rights (explicit modes; DR-15 flags drift)
- SY-04 — the sysusers fragment (content + idempotency)
- SY-08 — venv materialization (same-build pin, uv, lock)
- SY-09 — install-state exact-inverse uninstall (drift = loud refusal,
  foreign files untouched, operator data preserved)
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

from vesma.service import doctor_checks, fhs, unitgen
from vesma.service import system_install as si
from vesma.service.install import InstallError, install_component
from vesma.service.system_install import (
    SystemInstallError,
    install_system,
    read_system_profile,
    read_system_state,
    uninstall_system,
)
from vesma.store_migration import MIGRATE_CONFFILE_HEADER, MIGRATION_MARKER_NAME

ENGINE_VERSION = si._engine_version()


def _engine_version_on_pypi(version: str = ENGINE_VERSION) -> bool:
    """True when the checkout's engine version already resolves on PyPI.

    Release trains bump the version BEFORE the publish: the PR gate runs CI
    on the bumped tree while the wheel reaches PyPI only at the tag push
    (release.yml). The real-install leg below would then have nothing to
    install — on the DETERMINISTIC PyPI answer it skips instead of failing
    loud; version consistency itself stays guarded by
    tests/test_version_guard.py (#204). Train gap found on the 7.1.0 train
    (the leg is real-pip by design; earlier trains cancelled CI or ran it
    red — 1c774dd).
    """
    import json
    import urllib.request

    try:
        with urllib.request.urlopen("https://pypi.org/pypi/vesma/json", timeout=20) as resp:
            releases = json.load(resp).get("releases", {})
    except OSError:
        return True  # no answer — run the leg's usual path
    return version in releases


# ── Fixtures (dest-dir simulation, no root) ───────────────────────────


@dataclass
class Seam:
    """Recorded subprocess-seam calls (assertion surface)."""

    sysusers: list[Path] = field(default_factory=list)
    systemctl: list[list[str]] = field(default_factory=list)
    venvs: list[tuple[Path, tuple[str, ...]]] = field(default_factory=list)
    uv_envs: list[dict[str, str] | None] = field(default_factory=list)


@pytest.fixture
def sim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The temp deployment prefix: /etc, /var/lib, /usr/local under tmp."""
    prefix = tmp_path / "deploy"
    for segment in (
        "etc",
        "var/lib",
        "var/cache",
        "var/log",
        "usr/local/lib",
        "usr/local/share",
        "run",
    ):
        (prefix / segment).mkdir(parents=True)
    monkeypatch.setattr(fhs, "default_prefix", lambda: prefix)
    return prefix


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seam:
    """Stub every installer subprocess seam; record the calls."""
    record = Seam()

    def fake_materialize(
        venv_dir: Path,
        requirements: tuple[str, ...],
        mode: int,
        *,
        env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        record.venvs.append((venv_dir, requirements))
        record.uv_envs.append(env)
        (venv_dir / "bin").mkdir(parents=True)
        (venv_dir / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
        (venv_dir / "bin" / "vesma").write_text("#!/bin/sh\n", encoding="utf-8")
        return {"vesma": ENGINE_VERSION}

    monkeypatch.setattr(
        si, "_apply_sysusers", lambda fragment: record.sysusers.append(fragment) or "ok (stub)"
    )
    monkeypatch.setattr(
        si, "_systemctl_system", lambda args: record.systemctl.append(args) or "ok (stub)"
    )
    monkeypatch.setattr(si, "_materialize_venv", fake_materialize)
    return record


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The user profile isolated into tmp (HOME + XDG roots)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in (
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "XDG_RUNTIME_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    return home


@pytest.fixture(autouse=True)
def _no_real_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the HOST user systemd bus from the user install()."""
    from vesma.service import install as user_install

    monkeypatch.setattr(user_install, "_daemon_reload", lambda: "ok (stubbed)")
    monkeypatch.setattr(
        user_install, "_systemctl_user", lambda args: f"ok (stubbed: {' '.join(args)})"
    )


def _finding(findings: list, check_id: str):  # type: ignore[no-untyped-def]
    return next(f for f in findings if f.check_id == check_id)


# ── SY-01: profile stamp + isolation ──────────────────────────────────


class TestSy01ProfileAndIsolation:
    def test_install_stamps_the_system_profile(self, sim: Path, seams: Seam) -> None:
        result = install_system()
        assert result.state_path == sim / "var/lib/vesma/install-state.yaml"
        assert read_system_profile() == "system"
        doc = read_system_state()
        assert doc is not None
        assert doc["profile"] == "system"
        assert doc["generation"] == "v2"
        assert doc["engine_version"] == ENGINE_VERSION
        assert doc["prefix"] == str(sim)
        assert doc["schema"] == si.STATE_SCHEMA

    def test_user_and_system_coexist_disjoint(
        self, sim: Path, isolated_home: Path, seams: Seam
    ) -> None:
        from vesma.service.install import install as user_install_fn

        if not _engine_version_on_pypi():
            pytest.skip(
                f"vesma=={ENGINE_VERSION} is not on PyPI yet — release train: "
                "PR CI runs on the bumped tree before the tag publishes the wheel"
            )
        user_install_fn()  # the user profile (default)
        install_system()  # the system profile — same machine
        user_stamp = isolated_home / ".vesma" / "install-state.yaml"
        assert "profile: user" in user_stamp.read_text(encoding="utf-8")
        assert read_system_profile() == "system"
        # Disjoint data roots by construction: ~/.vesma vs /var/lib/vesma.
        assert not (sim / "var/lib/vesma" / ".vesma").exists()
        # The system install never wrote into the user tree.
        assert not (isolated_home / ".vesma" / "venv-").exists()

    def test_dr14_fails_on_data_root_collision(
        self, sim: Path, monkeypatch: pytest.MonkeyPatch, seams: Seam
    ) -> None:
        # The service-account HOME scenario: the user profile resolves
        # INSIDE the system data root (~/.vesma under /var/lib/vesma).
        home = sim / "var/lib/vesma" / ".vesma-home"
        home.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        install_system()
        finding = _finding(doctor_checks.run_service_checks(), "DR-14")
        assert finding.severity is doctor_checks.Severity.FAIL
        assert str(sim / "var/lib/vesma") in (finding.detail or "")

    def test_dr14_ok_without_system_install(self, isolated_home: Path) -> None:
        finding = _finding(doctor_checks.run_service_checks(), "DR-14")
        assert finding.severity is doctor_checks.Severity.OK

    def test_install_refuses_real_prefix_without_root(
        self, monkeypatch: pytest.MonkeyPatch, seams: Seam
    ) -> None:
        monkeypatch.setattr(fhs, "default_prefix", lambda: Path(os.sep))
        monkeypatch.setattr(si.os, "geteuid", lambda: 1000)
        with pytest.raises(SystemInstallError, match="sudo vesma system install"):
            install_system()
        # The uninstall root gate is the SHARED _require_root_for_real_prefix
        # (its fix hint names the install verb — the entry point into the flow).
        with pytest.raises(SystemInstallError, match="sudo vesma system install"):
            uninstall_system()


# ── SY-02: the FHS manifest is the single source of paths ─────────────


class TestSy02ManifestSingleSource:
    def test_manifest_loads_and_carries_the_s34_table(self) -> None:
        manifest = fhs.load_fhs_manifest()
        roles = {entry.role for entry in manifest.entries}
        required = {
            "config_root",
            "shared_config",
            "manifest_dir",
            "env_dir",
            "env_secrets",
            "sysusers_fragment",
            "system_unit",
            "code_root",
            "toolchain_pythons",
            "venv_engine",
            "venv_component",
            "distro_static",
            "data_root",
            "store_db",
            "component_data",
            "supervisor_history",
            "install_state",
            "cache_root",
            "log_root",
            "file_logs",
            "ipc_runtime",
        }
        missing = required - roles
        assert not missing, f"manifest roles missing: {missing}"

    def test_s34_anchor_rights(self) -> None:
        manifest = fhs.load_fhs_manifest()
        by_role = {e.role: e for e in manifest.entries}
        assert by_role["config_root"].mode == 0o750
        assert by_role["config_root"].owner == "root"
        assert by_role["config_root"].group == "vesma"
        assert by_role["shared_config"].mode == 0o640
        assert by_role["shared_config"].has_flag("conffile")
        assert by_role["component_manifest"].has_flag("conffile")
        assert by_role["env_secrets"].mode == 0o600  # the DR-15 FAIL gate
        assert by_role["data_root"].mode == 0o750
        assert by_role["store_db"].mode == 0o600
        assert by_role["install_state"].mode == 0o640
        assert by_role["system_unit"].mode == 0o644
        assert by_role["venv_engine"].mode == 0o755
        assert by_role["toolchain_pythons"].mode == 0o755
        assert by_role["toolchain_pythons"].owner == "root"
        assert by_role["toolchain_pythons"].group == "root"
        assert by_role["ipc_runtime"].has_flag("runtime-directory")
        assert by_role["log_root"].has_flag("opt-in")
        assert by_role["file_logs"].has_flag("opt-in")


class TestEnvSecretsLoaderContractAlignment:
    """Cards a7830757 + 055a4c58, TL decision 2026-11-08: the fail-closed
    env-file loader (src/vesma/service/envfile.py) is the ENFORCED
    contract — ``st_uid != euid`` is a start refusal (ENV_FILE_UNSAFE) —
    so the manifest's env_secrets ownership aligns UNDER the loader:
    ``vesma:vesma`` (the service account the supervisor runs as), never
    ``root:vesma`` (a root-owned secret file would be a guaranteed start
    refusal on every deployment). Mode stays exactly 0600."""

    def test_env_secrets_owned_by_the_service_account(self) -> None:
        entry = fhs.load_fhs_manifest().entry("env_secrets")
        assert entry.owner == "vesma"
        assert entry.group == "vesma"

    def test_env_secrets_mode_stays_the_exact_0600_gate(self) -> None:
        entry = fhs.load_fhs_manifest().entry("env_secrets")
        assert entry.mode == 0o600
        assert entry.has_flag("fail-closed")

    def test_no_other_fail_closed_role_carries_root_ownership(self) -> None:
        """env_secrets is the only role the loader owner-checks; if a
        future role joins the ``fail-closed`` flag class, its manifest
        ownership must be re-judged against the loader in the same wave
        (this pin makes the addition loud)."""
        offenders = [
            e.role
            for e in fhs.load_fhs_manifest().entries
            if e.has_flag("fail-closed") and e.owner == "root"
        ]
        assert offenders == []

    def test_data_plane_dirs_keep_the_manifest_0750_canon(self) -> None:
        """The 0700-vs-0750 conflict on the data dirs resolves to the
        manifest (canon = manifest, TL decision): data_root and
        component_data stay 0750 vesma:vesma — the prod drift line the
        operator applies is ``chmod 750``, never a manifest weakening."""
        by_role = {e.role: e for e in fhs.load_fhs_manifest().entries}
        for role in ("data_root", "component_data", "supervisor_history"):
            assert by_role[role].mode == 0o750, role
            assert by_role[role].owner == "vesma", role
            assert by_role[role].group == "vesma", role

    def test_created_paths_all_come_from_the_manifest(self, sim: Path, seams: Seam) -> None:
        install_system()
        doc = read_system_state()
        assert doc is not None
        manifest = fhs.load_fhs_manifest()
        # Every concrete path the flow CAN create: manifest entries with
        # the bundled component names and this build's revision filled in.
        names = ("board", "metrics")
        derived_suffixes = ("requirements-lock.txt", ".rpmnew")
        allowed: set[str] = set()
        for entry in manifest.entries:
            if "<name>" in entry.system_path and "<rev>" in entry.system_path:
                allowed |= {
                    str(fhs.resolve_system_path(entry, prefix=sim, name=n, rev=ENGINE_VERSION))
                    for n in names
                }
            elif "<name>" in entry.system_path:
                allowed |= {str(fhs.resolve_system_path(entry, prefix=sim, name=n)) for n in names}
            elif "<rev>" in entry.system_path:
                allowed.add(str(fhs.resolve_system_path(entry, prefix=sim, rev=ENGINE_VERSION)))
            else:
                allowed.add(str(fhs.resolve_system_path(entry, prefix=sim)))
        for raw in doc["artifacts"]:
            path = raw["path"]
            assert path in allowed or path.endswith(derived_suffixes), (
                f"artifact {path} is not manifest-derived (no path literals"
                " outside the manifest, SY-02)"
            )

    def test_template_substitution_is_validated(self) -> None:
        entry = fhs.load_fhs_manifest().entry("component_data")
        with pytest.raises(ValueError, match="component name"):
            fhs.resolve_system_path(entry, name="../escape")
        with pytest.raises(ValueError, match="component name"):
            fhs.resolve_system_path(entry)
        rev_entry = fhs.load_fhs_manifest().entry("venv_engine_revision")
        with pytest.raises(ValueError, match="revision id"):
            fhs.resolve_system_path(rev_entry, rev="6.0.0/etc")
        with pytest.raises(ValueError, match="revision id"):
            fhs.resolve_system_path(rev_entry, rev=None)


# ── SY-03: the system tree rights ─────────────────────────────────────


class TestSy03SystemTreeRights:
    def test_tree_modes_match_the_manifest(self, sim: Path, seams: Seam) -> None:
        install_system()
        manifest = fhs.load_fhs_manifest()
        for entry in manifest.entries:
            if "<name>" in entry.system_path or "<rev>" in entry.system_path:
                continue
            if entry.owner is None:
                continue  # /run/vesma — RuntimeDirectory's job
            path = fhs.resolve_system_path(entry, prefix=sim)
            if entry.has_flag("opt-in") or entry.role in ("store_db", "shared_config"):
                continue  # not created by the base install (engine-managed / operator conffile)
            assert path.exists(), f"{entry.role}: {path} missing after install"
            info = path.stat()
            assert stat.S_IMODE(info.st_mode) == entry.mode, (
                f"{entry.role}: {path} mode {format(stat.S_IMODE(info.st_mode), '04o')}"
                f" != manifest {format(entry.mode, '04o')}"
            )

    def test_runtime_and_log_planes_are_not_created(self, sim: Path, seams: Seam) -> None:
        install_system()
        assert not (sim / "run/vesma").exists()  # RuntimeDirectory=, not the installer
        assert not (sim / "var/log/vesma").exists()  # opt-in only (§3.9)
        # ADR-0058 Now-P0a: the conffile stays operator-provisioned — the
        # installer seeds ONLY the verified external-port inventory into
        # it (no operator sections appear).
        stamped = yaml.safe_load((sim / "etc/vesma/config.yaml").read_text(encoding="utf-8"))
        assert stamped == {
            "api": {"port": 8787},
            "mcp": {"front": {"port": 8790}},
            "mesh": {"tcp": {"port": 8790}},
        }

    def test_state_records_manifest_owners(self, sim: Path, seams: Seam) -> None:
        install_system()
        doc = read_system_state()
        assert doc is not None
        by_path = {a["path"]: a for a in doc["artifacts"]}
        config_root = by_path[str(sim / "etc/vesma")]
        assert (config_root["owner"], config_root["group"]) == ("root", "vesma")
        data_root = by_path[str(sim / "var/lib/vesma")]
        assert (data_root["owner"], data_root["group"]) == ("vesma", "vesma")

    def test_dr15_flags_mode_drift(self, sim: Path, seams: Seam) -> None:
        install_system()
        (sim / "etc/vesma/components.d").chmod(0o755)  # looser than manifest 0750
        finding = _finding(doctor_checks.run_service_checks(), "DR-15")
        assert finding.severity is doctor_checks.Severity.FAIL
        assert finding.fix_command is not None

    def test_dr15_ok_on_a_fresh_simulation(self, sim: Path, seams: Seam) -> None:
        install_system()
        finding = _finding(doctor_checks.run_service_checks(), "DR-15")
        # Modes match the manifest; the ownership leg drifts in a
        # non-root simulation (recorded, not applied) — that honest
        # drift is a FAIL with a fix command, never a silent OK.
        assert finding.severity in (doctor_checks.Severity.FAIL, doctor_checks.Severity.OK)
        if finding.severity is doctor_checks.Severity.FAIL:
            assert "owner" in finding.detail


# ── SY-04: the sysusers fragment ──────────────────────────────────────


class TestSy04Sysusers:
    def test_fragment_creates_vesma_account(self, sim: Path, seams: Seam) -> None:
        install_system()
        fragment = sim / "usr/local/lib/sysusers.d/vesma.conf"
        text = fragment.read_text(encoding="utf-8")
        assert "g     vesma" in text
        assert "u     vesma" in text
        # home = the data root; shell login is denied by sysusers design.
        assert "Home directory" in text
        assert str(sim / "var/lib/vesma") in text
        info = fragment.stat()
        assert stat.S_IMODE(info.st_mode) == 0o644

    def test_reinstall_never_duplicates_the_account(self, sim: Path, seams: Seam) -> None:
        install_system()
        fragment = sim / "usr/local/lib/sysusers.d/vesma.conf"
        first = fragment.read_text(encoding="utf-8")
        install_system()
        assert fragment.read_text(encoding="utf-8") == first
        assert first.count("u     vesma") == 1
        assert len(seams.sysusers) == 2  # applied on both runs, idempotently


# ── SY-08: venv materialization ───────────────────────────────────────


class TestSy08VenvMaterialization:
    def test_venvs_get_the_same_build_wheel_pin(self, sim: Path, seams: Seam) -> None:
        install_system()
        pins = {reqs for _, reqs in seams.venvs}
        assert ("vesma==" + ENGINE_VERSION,) in pins  # the engine venv
        # metrics is the bundled python child: same-build pin via the
        # {engine_version} placeholder.
        assert any("vesma==" + ENGINE_VERSION in reqs for _, reqs in seams.venvs if len(reqs) == 1)
        # Revisions are symlink-revision materialized under the manifest
        # code plane (ADR-0048: /usr/local/lib/vesma).
        for venv_dir, _ in seams.venvs:
            assert str(venv_dir).startswith(str(sim / "usr/local/lib/vesma"))

    def test_symlinks_point_inside_the_venvs_root(self, sim: Path, seams: Seam) -> None:
        install_system()
        engine = sim / "usr/local/lib/vesma/venv"
        assert engine.is_symlink()
        assert os.readlink(engine) == f"venv-{ENGINE_VERSION}"
        metrics = sim / "usr/local/lib/vesma/venvs/metrics"
        assert metrics.is_symlink()
        assert os.readlink(metrics) == f"metrics-{ENGINE_VERSION}"

    def test_lock_is_the_freeze_of_the_materialized_venv(self, sim: Path, seams: Seam) -> None:
        install_system()
        lock = sim / "var/lib/vesma/metrics/requirements-lock.txt"
        assert lock.read_text(encoding="utf-8") == f"vesma=={ENGINE_VERSION}\n"

    def test_reinstall_reuses_the_current_revision(self, sim: Path, seams: Seam) -> None:
        install_system()
        assert len(seams.venvs) == 2  # engine + metrics
        install_system()
        assert len(seams.venvs) == 2  # revisions reused — nothing re-materialized

    def test_materializer_refuses_without_uv(
        self, sim: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(si, "_uv_path", lambda: None)
        with pytest.raises(SystemInstallError, match="uv is not on PATH"):
            si._materialize_venv(sim / "usr/local/lib/vesma/venv-x", ("vesma==1.0.0",), 0o755)

    def test_pin_drift_after_materialization_is_loud(
        self, sim: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def lying_materialize(
            venv_dir: Path,
            requirements: tuple[str, ...],
            mode: int,
            **_kwargs: object,
        ) -> dict[str, str]:
            (venv_dir / "bin").mkdir(parents=True)
            (venv_dir / "bin" / "vesma").write_text("#!/bin/sh\n", encoding="utf-8")
            return {"vesma": "0.0.0-wrong"}  # freeze != the requested pin

        monkeypatch.setattr(si, "_materialize_venv", lying_materialize)
        with pytest.raises(SystemInstallError, match="venv drift right after materialization"):
            install_system()


# ── SY-09: install-state exact-inverse uninstall ──────────────────────


class TestSy09ExactInverseUninstall:
    def test_uninstall_removes_exactly_the_recorded_artifacts(self, sim: Path, seams: Seam) -> None:
        foreign = sim / "etc/foreign.conf"
        foreign.write_text("not vesma's\n", encoding="utf-8")
        install_system()
        result = uninstall_system()
        # Gone: config plane, code plane, unit, sysusers, static, state.
        for gone in (
            "etc/vesma",
            "etc/systemd/system/vesma.service",
            "usr/local/lib/sysusers.d/vesma.conf",
            "usr/local/lib/vesma",
            "usr/local/share/vesma",
            "var/lib/vesma/install-state.yaml",
        ):
            assert not (sim / gone).exists(), f"{gone} survived uninstall"
        # Foreign file untouched.
        assert foreign.read_text("utf-8") == "not vesma's\n"
        # Operator data preserved.
        assert (sim / "var/lib/vesma/history").is_dir()
        preserved_lines = [line for line in result.lines if line.startswith("preserved")]
        assert any("var/lib/vesma" in line for line in preserved_lines)

    def test_uninstall_dry_run_shows_plan_and_touches_nothing(self, sim: Path, seams: Seam) -> None:
        """G4 (CLI topology v2 wave B): dry-run = full phase-1 validation +
        the plan as ``dry-run:`` lines — zero mutations, zero systemctl."""
        install_system()
        systemctl_before = [list(c) for c in seams.systemctl]
        result = uninstall_system(dry_run=True)
        # The plan names every removal step without executing any.
        assert any(
            line.startswith("dry-run: would run: systemctl disable") for line in result.lines
        )
        assert any(line.startswith("dry-run: would remove") for line in result.lines)
        assert any(
            line.startswith("dry-run: would run: systemctl daemon-reload") for line in result.lines
        )
        assert any(line.startswith("dry-run: data plane preserved") for line in result.lines)
        assert not any(line.startswith("removed:") for line in result.lines)
        # Nothing was touched: the tree is exactly as the installer left it.
        assert (sim / "etc/vesma").is_dir()
        assert (sim / "usr/local/lib/vesma").is_dir()
        assert (sim / "var/lib/vesma/install-state.yaml").is_file()
        assert [list(c) for c in seams.systemctl] == systemctl_before
        # And the real uninstall still completes afterwards (same state).
        real = uninstall_system()
        assert any(line.startswith("removed:") for line in real.lines)

    def test_operator_data_survives_uninstall(self, sim: Path, seams: Seam) -> None:
        install_system()
        db = sim / "var/lib/vesma/vesma.db"
        db.write_text("sqlite", encoding="utf-8")
        board_data = sim / "var/lib/vesma/board/state.json"
        board_data.write_text("{}", encoding="utf-8")
        uninstall_system()
        assert db.read_text(encoding="utf-8") == "sqlite"
        assert board_data.exists()

    def test_uninstall_refuses_foreign_content_and_touches_nothing(
        self, sim: Path, seams: Seam
    ) -> None:
        install_system()
        stranger = sim / "etc/vesma/components.d/stranger.yaml"
        stranger.write_text("operator's own manifest\n", encoding="utf-8")
        unit = sim / "etc/systemd/system/vesma.service"
        with pytest.raises(SystemInstallError, match=r"stranger\.yaml"):
            uninstall_system()
        # Validation happens BEFORE mutation: nothing was removed.
        assert unit.exists()
        assert (sim / "etc/vesma").is_dir()
        assert stranger.exists()

    def test_uninstall_refuses_state_fs_drift(self, sim: Path, seams: Seam) -> None:
        install_system()
        (sim / "etc/systemd/system/vesma.service").unlink()  # someone ate the unit
        before = sorted(str(p.relative_to(sim)) for p in sim.rglob("*"))
        with pytest.raises(SystemInstallError, match="drift"):
            uninstall_system()
        after = sorted(str(p.relative_to(sim)) for p in sim.rglob("*"))
        assert before == after  # validate-then-mutate: a refusal is a no-op

    def test_uninstall_without_state_refuses(self, sim: Path, seams: Seam) -> None:
        with pytest.raises(SystemInstallError, match="no system install-state"):
            uninstall_system()

    def test_uninstall_tolerates_interrupted_install(self, sim: Path, seams: Seam) -> None:
        import yaml

        install_system()
        # Simulate a crash BEFORE the static leg materialized: the state
        # says "planned", the dir is absent.
        state_path = sim / "var/lib/vesma/install-state.yaml"
        doc = yaml.safe_load(state_path.read_text(encoding="utf-8"))
        for artifact in doc["artifacts"]:
            if artifact["path"] == str(sim / "usr/local/share/vesma"):
                artifact["status"] = "planned"
        state_path.write_text(
            yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8"
        )
        (sim / "usr/local/share/vesma").rmdir()
        result = uninstall_system()
        assert any("not materialized" in line for line in result.lines)


# ── Installer wave 2026-10-23: F2 sysusers ordering ───────────────────


class _FakeAccount:
    """Duck-typed ``pwd.struct_passwd``/``grp.struct_group`` for the fake
    account database."""

    def __init__(self, uid: int, gid: int) -> None:
        self.pw_uid = uid
        self.pw_gid = gid
        self.gr_gid = gid


class TestF2SysusersOrdering:
    def test_fresh_machine_fragment_precedes_first_vesma_resolution(
        self, sim: Path, seams: Seam, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The F2 pin: a machine with NO vesma account installs cleanly —
        the sysusers fragment is written and applied BEFORE the first
        ownership resolution that needs the account (the old order was
        dead-on-arrival: the remediation pointed at a step that had not
        run)."""
        import grp as grp_mod
        import pwd as pwd_mod

        events: list[str] = []
        accounts: dict[str, Any] = {"root": pwd_mod.getpwnam("root")}
        groups: dict[str, Any] = {"root": grp_mod.getgrnam("root")}

        def fake_getpwnam(name: str) -> Any:
            events.append(f"resolve-user:{name}")
            if name not in accounts:
                raise KeyError(name)
            return accounts[name]

        def fake_getgrnam(name: str) -> Any:
            events.append(f"resolve-group:{name}")
            if name not in groups:
                raise KeyError(name)
            return groups[name]

        def fake_apply_sysusers(fragment: Path) -> str:
            events.append("sysusers-applied")
            # systemd-sysusers did its job: the account now exists.
            accounts["vesma"] = _FakeAccount(4242, 4242)
            groups["vesma"] = _FakeAccount(4242, 4242)
            return "ok"

        monkeypatch.setattr(si.pwd, "getpwnam", fake_getpwnam)
        monkeypatch.setattr(si.grp, "getgrnam", fake_getgrnam)
        monkeypatch.setattr(si, "_apply_sysusers", fake_apply_sysusers)
        monkeypatch.setattr(si.os, "geteuid", lambda: 0)  # ownership APPLIED
        monkeypatch.setattr(  # a non-root runner cannot chown — record only
            si.os, "chown", lambda p, u, g: events.append(f"chown:{u}:{g}")
        )
        result = install_system()
        assert read_system_profile() == "system"
        assert "sysusers-applied" in events
        assert events.index("sysusers-applied") < events.index("resolve-user:vesma")
        assert any(event == "chown:4242:4242" for event in events)  # the data-root chown
        assert result.state_path.exists()

    def test_failed_sysusers_leaves_an_honest_remediation(
        self, sim: Path, seams: Seam, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When systemd-sysusers cannot create the account, the refusal
        must describe THIS run's reality (fragment written + applied at
        the start, its status reported) — never the old dead-on-arrival
        «re-run and it will apply the fragment»."""
        sysusers_skip = "skipped: systemd-sysusers not found (fragment applied on next boot)"
        monkeypatch.setattr(si, "_apply_sysusers", lambda fragment: sysusers_skip)
        monkeypatch.setattr(si.os, "geteuid", lambda: 0)
        import pwd as pwd_mod

        real_getpwnam = pwd_mod.getpwnam  # captured BEFORE the patch

        def no_vesma_user(name: str) -> Any:
            if name == "vesma":
                raise KeyError(name)
            return real_getpwnam(name)

        monkeypatch.setattr(si.pwd, "getpwnam", no_vesma_user)
        monkeypatch.setattr(si.os, "chown", lambda p, u, g: None)  # non-root runner
        with pytest.raises(SystemInstallError) as excinfo:
            install_system()
        message = str(excinfo.value)
        assert "does not exist" in message
        assert "applied at the START of this run" in message
        assert "systemd-sysusers: skipped" in message
        # The fragment IS on disk (step 0 ran before the failure).
        assert fhs.system_sysusers_path(sim).exists()


# ── Installer wave 2026-10-23: F3 canonical toolchain path ────────────


class TestF3CanonicalToolchain:
    def test_materialize_leg_targets_the_manifest_toolchain_slot(
        self, sim: Path, seams: Seam, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UV_PYTHON_INSTALL_DIR for the materialize leg is the
        manifest-resolved toolchain slot — an ambient (sudo's) value
        never wins, and the slot is HOME-independent, never the data
        plane, never a revision tree."""
        monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", "/tmp/decoy-sudo-uv-pythons")
        install_system()
        toolchain = fhs.system_toolchain_pythons(sim)
        assert seams.uv_envs, "the materialize leg never ran"
        for env in seams.uv_envs:
            assert env is not None
            assert env["UV_PYTHON_INSTALL_DIR"] == str(toolchain)
        home = Path(os.environ.get("HOME", "/root"))
        assert not toolchain.is_relative_to(home)
        assert not toolchain.is_relative_to(fhs.system_data_root(sim))
        # C1 freshness: no pythons under the data root, none under a revision.
        assert not (fhs.system_data_root(sim) / "pythons").exists()
        for venv_dir, _ in seams.venvs:
            assert not (venv_dir / "pythons").exists()

    def test_toolchain_slot_state_row_and_rights(self, sim: Path, seams: Seam) -> None:
        install_system()
        doc = read_system_state()
        assert doc is not None
        row = next(a for a in doc["artifacts"] if a["role"] == "toolchain_pythons")
        assert row["remove_mode"] == "rmtree"  # uv owns the content — exact-inverse
        assert (row["mode"], row["owner"], row["group"]) == ("0755", "root", "root")
        slot = fhs.system_toolchain_pythons(sim)
        assert slot.is_dir()
        assert stat.S_IMODE(slot.stat().st_mode) == 0o755

    def test_toolchain_slot_follows_the_exact_inverse(self, sim: Path, seams: Seam) -> None:
        install_system()
        assert fhs.system_toolchain_pythons(sim).is_dir()
        uninstall_system()
        assert not fhs.system_toolchain_pythons(sim).exists()


# ── ADR-0048: the installer-lane code plane lives under /usr/local ────


class TestAdr0048InstallerLaneCodePlane:
    """The /usr/local table is a PINNED contract (ADR-0048): admin
    software belongs in /usr/local (FHS; ostree's /usr/local is a
    persistent var/usrlocal symlink), /usr is the package manager's
    territory — the future rpm lane ships its OWN manifest there."""

    def test_manifest_table_carries_the_usrlocal_forms(self) -> None:
        manifest = fhs.load_fhs_manifest()
        by_role = {e.role: e for e in manifest.entries}
        expected = {
            "code_root": "/usr/local/lib/vesma",
            "toolchain_pythons": "/usr/local/lib/vesma/pythons",
            "venv_engine_revision": "/usr/local/lib/vesma/venv-<rev>",
            "venv_engine": "/usr/local/lib/vesma/venv",
            "venv_component_root": "/usr/local/lib/vesma/venvs",
            "venv_component_revision": "/usr/local/lib/vesma/venvs/<name>-<rev>",
            "venv_component": "/usr/local/lib/vesma/venvs/<name>",
            "distro_static": "/usr/local/share/vesma",
            "sysusers_fragment": "/usr/local/lib/sysusers.d/vesma.conf",
        }
        for role, system_path in expected.items():
            assert by_role[role].system_path == system_path, (
                f"{role}: {by_role[role].system_path} != {system_path} (ADR-0048)"
            )

    def test_no_installer_role_targets_usr_lib_or_usr_share(self) -> None:
        """/usr = the package manager's territory (FHS; immutable on
        ostree): NO role of the INSTALLER lane may target /usr/lib or
        /usr/share — the rpm lane's own manifest owns those forms."""
        for entry in fhs.load_fhs_manifest().entries:
            assert not entry.system_path.startswith("/usr/lib/"), (
                f"{entry.role}: {entry.system_path} (installer lane must"
                " not write under /usr/lib — ADR-0048)"
            )
            assert not entry.system_path.startswith("/usr/share/"), (
                f"{entry.role}: {entry.system_path} (installer lane must"
                " not write under /usr/share — ADR-0048)"
            )

    def test_installed_code_plane_lives_under_usr_local(self, sim: Path, seams: Seam) -> None:
        install_system()
        # Every venv the installer materialized is under the manifest
        # code plane — /usr/local/lib/vesma, never /usr/lib/vesma.
        for venv_dir, _ in seams.venvs:
            assert venv_dir.is_relative_to(sim / "usr/local/lib/vesma")
            assert not venv_dir.is_relative_to(sim / "usr/lib")
        assert (sim / "usr/local/lib/vesma/pythons").is_dir()  # toolchain slot
        assert (sim / "usr/local/share/vesma").is_dir()  # distro static
        assert (sim / "usr/local/lib/sysusers.d/vesma.conf").is_file()
        assert not (sim / "usr/lib/vesma").exists()
        assert not (sim / "usr/share/vesma").exists()

    def test_sysusers_fragment_is_applied_as_an_explicit_file(
        self, sim: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The install-time apply runs `systemd-sysusers <fragment-path>`
        (an explicit file argument — /usr/local/lib/sysusers.d is a
        systemd-sysusers search dir, so boot-time pickup also works)."""
        calls: list[list[str]] = []
        monkeypatch.setattr(si.shutil, "which", lambda name: "/fake/systemd-sysusers")
        monkeypatch.setattr(
            si.subprocess,
            "run",
            lambda argv, **_kwargs: (
                calls.append(list(argv))
                or type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            ),
        )
        fragment = sim / "usr/local/lib/sysusers.d/vesma.conf"
        assert si._apply_sysusers(fragment) == "ok"
        assert calls == [["/fake/systemd-sysusers", str(fragment)]]


# ── ADR-0048 leg 2: the typed EROFS refusal (card 151a55ff) ───────────


class TestAdr0048ErofsTypedRefusal:
    """An EROFS failure on a code-plane leg is the TYPED refusal with the
    atomic-distro remediation; the atomic detection words the message
    only — the refusal is always by the EROFS fact (ADR-0048 Decision 5).
    A non-EROFS OSError keeps the previous classification."""

    @staticmethod
    def _ro_at(prefix: str, errno_value: int) -> Any:
        """A _ensure_dir wrapper raising the given errno under ``prefix``."""
        real_ensure = si._ensure_dir

        def failing(path: Path, mode: int) -> bool:
            if prefix in str(path):
                raise OSError(errno_value, os.strerror(errno_value))
            return real_ensure(path, mode)

        return failing

    def test_erofs_on_a_code_plane_leg_refuses_typed(
        self, sim: Path, seams: Seam, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(si, "_ensure_dir", self._ro_at("usr/local/lib/vesma", errno.EROFS))
        with pytest.raises(si.SystemInstallReadOnlyTargetError) as excinfo:
            install_system()
        message = str(excinfo.value)
        assert "EROFS" in message
        assert "rpm-ostree usroverlay" in message
        assert "rpm package" in message
        # The refusal integrates with the interrupted-install discipline:
        # the earlier legs' state survives for the doctor to inventory.
        assert read_system_profile() == "system"

    def test_erofs_remediation_carries_the_atomic_hints(
        self, sim: Path, seams: Seam, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(si, "_ensure_dir", self._ro_at("usr/local/lib/vesma", errno.EROFS))
        monkeypatch.setattr(
            si,
            "_atomic_system_hints",
            lambda: ["detected: os-release VARIANT_ID=silverblue"],
        )
        with pytest.raises(si.SystemInstallReadOnlyTargetError) as excinfo:
            install_system()
        assert "VARIANT_ID=silverblue" in str(excinfo.value)
        assert "rpm-ostree usroverlay" in str(excinfo.value)

    def test_erofs_on_the_sysusers_fragment_leg_refuses_typed(
        self, sim: Path, seams: Seam, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_write = si._atomic_write

        def ro_write(path: Path, data: str, mode: int) -> None:
            if str(path).endswith("sysusers.d/vesma.conf"):
                raise OSError(errno.EROFS, "Read-only file system")
            real_write(path, data, mode)

        monkeypatch.setattr(si, "_atomic_write", ro_write)
        with pytest.raises(si.SystemInstallReadOnlyTargetError) as excinfo:
            install_system()
        assert str(sim / "usr/local/lib/sysusers.d/vesma.conf") in str(excinfo.value)
        # Step 0 precedes the state write: nothing else was recorded.
        assert read_system_state() is None

    def test_non_erofs_oserror_keeps_the_previous_classification(
        self, sim: Path, seams: Seam, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The previous classification for a non-EROFS OSError on a leg is
        # the raw OSError propagation (EACCES/ENOSPC/… never masquerade
        # as the read-only refusal).
        monkeypatch.setattr(si, "_ensure_dir", self._ro_at("usr/local/lib/vesma", errno.EACCES))
        with pytest.raises(OSError) as excinfo:
            install_system()
        assert not isinstance(excinfo.value, SystemInstallError)
        assert excinfo.value.errno == errno.EACCES

    def test_typed_refusal_exit_code_is_stable(self) -> None:
        # The C15 taxonomy discipline (ADR-0047): a typed refusal with a
        # STABLE exit code, additive to the mover's 1-16 window.
        assert issubclass(si.SystemInstallReadOnlyTargetError, SystemInstallError)
        assert si.SystemInstallReadOnlyTargetError.exit_code == 17
        assert si.READ_ONLY_TARGET_EXIT_CODE == 17

    def test_atomic_hints_from_boot_marker_and_os_release(self, tmp_path: Path) -> None:
        (tmp_path / "run").mkdir()
        (tmp_path / "run" / "ostree-booted").write_text("IS_OSTREE=1\n", encoding="utf-8")
        (tmp_path / "etc").mkdir()
        (tmp_path / "etc" / "os-release").write_text(
            'ID=fedora\nVARIANT_ID="silverblue"\n', encoding="utf-8"
        )
        hints = si._atomic_system_hints(tmp_path)
        assert any("ostree-booted" in hint for hint in hints)
        assert any("silverblue" in hint for hint in hints)

    def test_atomic_hints_fall_back_to_usr_lib_os_release(self, tmp_path: Path) -> None:
        (tmp_path / "usr" / "lib").mkdir(parents=True)
        (tmp_path / "usr" / "lib" / "os-release").write_text(
            'VARIANT_ID="coreos"\n', encoding="utf-8"
        )
        hints = si._atomic_system_hints(tmp_path)
        assert hints == ["detected: os-release VARIANT_ID=coreos"]

    def test_no_atomic_hints_on_a_plain_system(self, tmp_path: Path) -> None:
        (tmp_path / "etc").mkdir()
        (tmp_path / "etc" / "os-release").write_text(
            'ID=fedora\nVARIANT_ID="workstation"\n', encoding="utf-8"
        )
        assert si._atomic_system_hints(tmp_path) == []


# ── Installer wave 2026-10-23: F9 adopted-conffile uninstall ──────────


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _plant_migration_marker(sim: Path, config: Path, sha: str) -> None:
    """Plant the mover-shaped marker (the REAL mover shape is pinned by
    the round-trip test in test_store_migration_system.py)."""
    marker = fhs.system_data_root(sim) / MIGRATION_MARKER_NAME
    marker.write_text(
        json.dumps(
            {
                "migrated_at": "2026-10-23T00:00:00+00:00",
                "records": 1,
                "conffile": {"path": str(config), "sha256": sha},
                "source_home": "/home/operator/.vesma",
                "snapshot_dir": "/tmp/migrate-snapshot-1",
                "tool": "vesma migrate-store",
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )


class TestF9AdoptedConffile:
    def _installed_and_migrated(self, sim: Path) -> Path:
        config = fhs.system_config_path(sim)
        config.write_text(
            f"{MIGRATE_CONFFILE_HEADER} 2026-10-23T00:00:00+00:00\nvesma:\n  db_name: vesma.db\n",
            encoding="utf-8",
        )
        _plant_migration_marker(sim, config, _sha256(config))
        return config

    def test_stale_evidence_refuses_and_keeps_the_file(self, sim: Path, seams: Seam) -> None:
        install_system()
        config = fhs.system_config_path(sim)
        # Scenario A: operator-written bytes (no mover header), marker
        # claims them — the header check refuses the adoption.
        config.write_text("api:\n  host: 127.0.0.1\n", encoding="utf-8")
        _plant_migration_marker(sim, config, _sha256(config))
        with pytest.raises(SystemInstallError, match="foreign content"):
            uninstall_system()
        assert config.read_text(encoding="utf-8") == "api:\n  host: 127.0.0.1\n"
        # Scenario B: header present, marker sha does not match the bytes.
        config.write_text(
            f"{MIGRATE_CONFFILE_HEADER} 2026-10-23T00:00:00+00:00\nreal: bytes\n",
            encoding="utf-8",
        )
        _plant_migration_marker(sim, config, "0" * 64)
        with pytest.raises(SystemInstallError, match="foreign content"):
            uninstall_system()
        assert config.read_text(encoding="utf-8").endswith("real: bytes\n")

    def test_operator_edit_after_migrate_refuses(self, sim: Path, seams: Seam) -> None:
        install_system()
        config = self._installed_and_migrated(sim)
        # The operator edits AFTER the migration: post-migration edits
        # are operator data, never silently deleted.
        config.write_text(
            f"{MIGRATE_CONFFILE_HEADER} 2026-10-23T00:00:00+00:00\noperator: edit\n",
            encoding="utf-8",
        )
        with pytest.raises(SystemInstallError, match="foreign content"):
            uninstall_system()
        assert "operator: edit" in config.read_text(encoding="utf-8")
        # The refusal mutated nothing: the install-state is untouched.
        assert (fhs.system_install_state_path(sim)).exists()

    def test_marker_without_install_state_refuses_typed(self, sim: Path) -> None:
        data_root = fhs.system_data_root(sim)
        data_root.mkdir(parents=True, exist_ok=True)
        _plant_migration_marker(sim, fhs.system_config_path(sim), "0" * 64)
        with pytest.raises(SystemInstallError, match="no system install-state"):
            uninstall_system()

    def test_predicate_holds_all_five_checks(self, sim: Path, seams: Seam) -> None:
        """Scope + evidence: (a) ONLY the fhs-resolved shared_config path
        can ever adopt; (b) the state must say profile: system; (c/d/e)
        the marker record, header and sha must all match."""
        install_system()
        config = self._installed_and_migrated(sim)
        state = read_system_state()
        assert state is not None
        assert si._adopted_migrated_conffile(config, state, prefix=sim) is True
        # (b) broken: a user-profile stamp adopts nothing.
        wrong_profile = dict(state)
        wrong_profile["profile"] = "user"
        assert si._adopted_migrated_conffile(config, wrong_profile, prefix=sim) is False
        # (a) broken: a secrets-zone path is refused even with a marker
        # record naming it — forgeable evidence never widens the scope.
        evil = fhs.system_env_dir(sim) / "evil.env"
        evil.parent.mkdir(parents=True, exist_ok=True)
        evil.write_text("K=v\n", encoding="utf-8")
        _plant_migration_marker(sim, evil, _sha256(evil))
        assert si._adopted_migrated_conffile(evil, state, prefix=sim) is False
        # (e) broken: an edited file adopts nothing.
        config.write_text("tampered: yes\n", encoding="utf-8")
        assert si._adopted_migrated_conffile(config, state, prefix=sim) is False


# ── The system unit (unitgen.generate_system_unit) ────────────────────


class TestSystemUnit:
    def test_unit_contract(self, sim: Path, seams: Seam) -> None:
        install_system()
        unit = (sim / "etc/systemd/system/vesma.service").read_text(encoding="utf-8")
        assert "User=vesma" in unit
        assert "Group=vesma" in unit
        assert "RuntimeDirectory=vesma" in unit
        assert "RuntimeDirectoryMode=0750" in unit
        assert "WantedBy=multi-user.target" in unit
        assert 'Environment="PYTHONNOUSERSITE=1"' in unit
        assert f"ExecStart={sim}/usr/local/lib/vesma/venv/bin/vesma service run" in unit
        assert "%h" not in unit  # a system unit has no home tilde
        # The opt-in log root renders with the systemd '-' prefix.
        assert f"-{sim}/var/log/vesma" in unit
        # Supply-chain boundary: the code + static trees read-only.
        assert f"ReadOnlyPaths={sim}/usr/local/lib/vesma {sim}/usr/local/share/vesma" in unit

    def test_unit_carries_config_wiring(self, sim: Path, seams: Seam) -> None:
        """Card 4c8a0cbe: the system unit wires the engine's config chain.

        Without VESMA_CONFIG + WorkingDirectory the daemon started
        zero-config and silently served an empty auto-store under the
        account's $HOME/.vesma while health read ok (the 2026-10-28
        field incident on core-51). These pins are the regression gate:
        a generator that drops either line fails here.
        """
        install_system()
        unit = (sim / "etc/systemd/system/vesma.service").read_text(encoding="utf-8")
        # The FHS conffile rides the unit explicitly (env → ./config.yaml
        # → $HOME/.vesma/config.yaml never reaches /etc/vesma otherwise).
        assert f'Environment="VESMA_CONFIG={sim}/etc/vesma/config.yaml"' in unit
        # Working directory = the FHS data root (in ReadWritePaths — the
        # chdir succeeds under ProtectSystem=strict).
        assert f"WorkingDirectory={sim}/var/lib/vesma" in unit

    def test_generator_refuses_relative_venv(self) -> None:
        with pytest.raises(unitgen.UnitGenerationError, match="absolute"):
            unitgen.generate_system_unit(
                Path("relative/venv"),
                (),
                (),
                config_path=Path("/etc/vesma/config.yaml"),
                working_directory=Path("/var/lib/vesma"),
            )


# ── Root-gated leg (env-gated: VESMA_TEST_SYSTEM_ROOT=1 AND euid 0) ───

ROOT_GATE = "VESMA_TEST_SYSTEM_ROOT"


@pytest.mark.skipif(
    os.environ.get(ROOT_GATE) != "1" or os.geteuid() != 0,
    reason=f"real-ownership leg: needs euid 0 and {ROOT_GATE}=1 (dest-dir sim covers the rest)",
)
class TestRealOwnership:
    def test_ownership_applied_when_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The full flow with REAL ownership into a temp prefix.

        The venv leg stays stubbed (a real `uv pip install` needs the
        network — this leg exists to prove the CHOWN semantics). Needs
        the vesma account; on a runner without it the loud refusal is
        the assertion instead.
        """
        import grp
        import pwd
        import shutil

        prefix = tmp_path / "deploy"
        for segment in ("etc", "var/lib", "var/cache", "usr/local/lib", "usr/local/share"):
            (prefix / segment).mkdir(parents=True)
        monkeypatch.setattr(
            si,
            "_apply_sysusers",
            lambda fragment: "skipped: test runner (fragment on disk)",
        )
        monkeypatch.setattr(si, "_systemctl_system", lambda args: "ok (stub)")

        def net_free_venv(
            venv_dir: Path,
            requirements: tuple[str, ...],
            mode: int,
            **_kwargs: object,
        ) -> dict[str, str]:
            (venv_dir / "bin").mkdir(parents=True)
            (venv_dir / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
            (venv_dir / "bin" / "vesma").write_text("#!/bin/sh\n", encoding="utf-8")
            return {"vesma": ENGINE_VERSION}

        monkeypatch.setattr(si, "_materialize_venv", net_free_venv)

        try:
            pwd.getpwnam("vesma")
        except KeyError:
            with pytest.raises(SystemInstallError, match="sysusers"):
                install_system(prefix)
            return

        result = install_system(prefix)
        config_root = prefix / "etc/vesma"
        assert config_root.stat().st_uid == pwd.getpwnam("root").pw_uid
        assert config_root.stat().st_gid == grp.getgrnam("vesma").gr_gid
        data_root = prefix / "var/lib/vesma"
        assert data_root.stat().st_uid == pwd.getpwnam("vesma").pw_uid
        assert result.state_path.exists()
        shutil.rmtree(prefix, ignore_errors=True)


# ── CLI wiring: `vesma service install|uninstall --system` ────────────


class TestCliWiring:
    def test_install_system_flag_dispatches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from typer.testing import CliRunner

        from vesma.cli import service as service_cli

        called: list[bool] = []

        def fake_install_system() -> si.SystemInstallResult:
            called.append(True)
            return si.SystemInstallResult(
                lines=("line",),
                state_path=Path("/tmp/state.yaml"),
                unit_path=Path("/tmp/vesma.service"),
                engine_venv=Path("/tmp/venv"),
                revisions=(),
            )

        monkeypatch.setattr(service_cli, "install_system", fake_install_system)
        result = CliRunner().invoke(service_cli.service_app, ["install", "--system"])
        assert result.exit_code == 0, result.output
        assert called == [True]

    def test_uninstall_system_flag_dispatches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from typer.testing import CliRunner

        from vesma.cli import service as service_cli

        called: list[bool] = []

        def fake_uninstall_system() -> si.SystemUninstallResult:
            called.append(True)
            return si.SystemUninstallResult(lines=("removed: x",))

        monkeypatch.setattr(service_cli, "uninstall_system", fake_uninstall_system)
        result = CliRunner().invoke(service_cli.service_app, ["uninstall", "--system"])
        assert result.exit_code == 0, result.output
        assert called == [True]

    def test_uninstall_system_refuses_name_and_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from typer.testing import CliRunner

        from vesma.cli import service as service_cli

        monkeypatch.setattr(
            service_cli, "uninstall_system", lambda: pytest.fail("must refuse before dispatch")
        )
        for args in (["uninstall", "--system", "board"], ["uninstall", "--system", "--all"]):
            result = CliRunner().invoke(service_cli.service_app, args)
            assert result.exit_code == 1, args
            assert "do not combine" in result.output


# ── Binary child slots (component-platform wave Q, ArchCom 2026-10-29) ─


def _write_binary_child_manifest(
    components: Path,
    name: str,
    sha: str,
    *,
    binary_path: str | None = None,
    pin: str | None = None,
) -> Path:
    """One operator-authored BINARY child manifest in the system
    components.d (non-python child-process — the binary leg, never the
    venv leg)."""
    pin_line = f"    artifact_sha256: {pin or sha}\n" if (pin or sha) else ""
    binary_block = f"  binary:\n    path: {binary_path}\n" if binary_path else ""
    target = components / f"{name}.yaml"
    target.write_text(
        "apiVersion: vesma.component/v1\n"
        "kind: child-process\n"
        "metadata:\n"
        f"  name: {name}\n"
        "  version: 1.0.0\n"
        "  tier: optional\n"
        "  description: fake system binary child\n"
        "  provenance:\n"
        "    repo: https://example.com/mesh-node\n"
        "    license: MIT\n"
        f"{pin_line}"
        "launch:\n"
        "  argv:\n"
        f"    - /usr/local/bin/{name}\n"
        f"{binary_block}"
        "stop:\n"
        "  signal: SIGTERM\n"
        "  grace_period: 5s\n",
        encoding="utf-8",
    )
    return target


class TestBinarySlotManifestRoles:
    """The manifest table: the binary slot roles sit in the code plane
    under /usr/local (the installer lane), installer-materialized."""

    def test_roles_and_paths(self) -> None:
        manifest = fhs.load_fhs_manifest()
        by_role = {e.role: e for e in manifest.entries}
        root = by_role["binary_bin_root"]
        artifact = by_role["binary_artifact"]
        assert root.system_path == "/usr/local/lib/vesma/bin"
        assert root.kind == "dir"
        assert root.user_path == "~/.vesma/bin"
        assert artifact.system_path == "/usr/local/lib/vesma/bin/<name>"
        assert artifact.kind == "file"
        assert artifact.user_path == "~/.vesma/bin/<name>"
        assert artifact.mode == 0o755
        for entry in (root, artifact):
            assert entry.has_flag("installer-materialized")
            assert (entry.owner, entry.group) == ("root", "vesma")
        # create-order: the slots sit with the venv plane, before the
        # distribution static.
        roles = [e.role for e in manifest.entries]
        assert roles.index("venv_component") < roles.index("binary_bin_root")
        assert roles.index("binary_artifact") < roles.index("distro_static")

    def test_resolvers(self, sim: Path) -> None:
        assert fhs.system_binary_bin_root(sim) == sim / "usr/local/lib/vesma/bin"
        assert fhs.system_binary_artifact("mesh-node", sim) == (
            sim / "usr/local/lib/vesma/bin/mesh-node"
        )
        with pytest.raises(ValueError, match="component name"):
            fhs.system_binary_artifact("../escape", sim)

    def test_root_dir_is_created_by_every_install_and_matches_the_manifest(
        self, sim: Path, seams: Seam
    ) -> None:
        install_system()
        root = fhs.system_binary_bin_root(sim)
        assert root.is_dir()
        entry = fhs.load_fhs_manifest().entry("binary_bin_root")
        assert stat.S_IMODE(root.stat().st_mode) == entry.mode


class TestSystemBinaryMaterialization:
    """The installer materializes a binary child's pinned artifact into
    its FHS slot: sha-pinned fail-closed, idempotent, state-recorded,
    exact-inversely uninstallable."""

    @pytest.fixture
    def binary_child(self, sim: Path, tmp_path: Path) -> tuple[Path, Path, str]:
        """A source artifact outside the conffile zone + its sha + the
        manifest in the system components.d (launch.binary.path absolute)."""
        source_dir = tmp_path / "artifacts"
        source_dir.mkdir()
        source = source_dir / "mesh-node"
        source.write_bytes(b"\x7fELF system fake payload")
        sha = hashlib.sha256(source.read_bytes()).hexdigest()
        components = fhs.system_components_dir(sim)
        components.mkdir(parents=True, exist_ok=True)
        _write_binary_child_manifest(components, "mesh-node", sha, binary_path=str(source))
        return source, fhs.system_binary_artifact("mesh-node", sim), sha

    def test_flow_materializes_from_launch_binary_path(
        self, sim: Path, seams: Seam, binary_child: tuple[Path, Path, str]
    ) -> None:
        source, slot, _ = binary_child
        install_system()
        assert slot.is_file()
        assert slot.read_bytes() == source.read_bytes()
        assert stat.S_IMODE(slot.stat().st_mode) == 0o755
        doc = read_system_state()
        assert doc is not None
        by_path = {a["path"]: a for a in doc["artifacts"]}
        assert by_path[str(slot)]["role"] == "binary_artifact"
        assert by_path[str(slot)]["remove_mode"] == "file"
        root_row = by_path[str(fhs.system_binary_bin_root(sim))]
        assert root_row["role"] == "binary_bin_root"
        assert root_row["remove_mode"] == "rmtree"

    def test_flow_refuses_without_source_then_verb_completes_it(
        self, sim: Path, seams: Seam, isolated_home: Path, tmp_path: Path
    ) -> None:
        """The ratified operator flow: the pin lives in the manifest, the
        source is operator-local — the flow refuses fail-closed, the
        `--binary` verb materializes + records, the re-run goes current."""
        source_dir = tmp_path / "artifacts"
        source_dir.mkdir()
        source = source_dir / "mesh-node"
        source.write_bytes(b"\x7fELF operator-local payload")
        sha = hashlib.sha256(source.read_bytes()).hexdigest()
        components = fhs.system_components_dir(sim)
        components.mkdir(parents=True, exist_ok=True)
        _write_binary_child_manifest(components, "mesh-node", sha)
        with pytest.raises(SystemInstallError, match="no materializable source"):
            install_system()
        slot = fhs.system_binary_artifact("mesh-node", sim)
        assert not slot.exists()
        _, lines = si.install_system_binary("mesh-node", source, sim)
        assert slot.read_bytes() == source.read_bytes()
        assert any("sha256 verified" in line for line in lines)
        result = install_system()
        assert any("binary (current)" in line for line in result.lines)
        by_path = {a["path"]: a for a in read_system_state()["artifacts"]}
        assert by_path[str(slot)]["status"] == "kept"

    def test_flow_refuses_without_the_sha_pin(
        self, sim: Path, seams: Seam, isolated_home: Path, tmp_path: Path
    ) -> None:
        components = fhs.system_components_dir(sim)
        components.mkdir(parents=True, exist_ok=True)
        _write_binary_child_manifest(components, "mesh-node", "")
        with pytest.raises(SystemInstallError, match="binary components pin their artifact"):
            install_system()
        assert not fhs.system_binary_artifact("mesh-node", sim).exists()

    def test_reinstall_keeps_the_current_slot(
        self, sim: Path, seams: Seam, binary_child: tuple[Path, Path, str]
    ) -> None:
        source, slot, _ = binary_child
        install_system()
        source.unlink()  # a current slot never re-asks for the source
        install_system()
        assert slot.read_bytes() == b"\x7fELF system fake payload"

    def test_verb_replaces_behind_the_bak_after_a_pin_update(
        self, sim: Path, seams: Seam, binary_child: tuple[Path, Path, str]
    ) -> None:
        source, slot, sha = binary_child
        install_system()
        # The operator swaps the slot out-of-band (the drift the slot
        # invariant exists to close): the slot no longer matches the pin.
        tampered = b"\x7fELF tampered payload"
        slot.write_bytes(tampered)
        upgraded = source.parent / "mesh-node-v2"
        upgraded.write_bytes(b"\x7fELF upgraded payload")
        backup = slot.with_name(slot.name + ".pre-regen.bak")
        # Refusal first: the manifest still pins the OLD sha — and the
        # refusal precedes ANY mutation (no backup, slot untouched).
        with pytest.raises(SystemInstallError, match="hash mismatch"):
            si.install_system_binary("mesh-node", upgraded, sim)
        assert slot.read_bytes() == tampered
        assert not backup.exists()
        # The operator updates the pin, then the verb replaces the slot
        # BEHIND the one-time backup (the manifests' divergence-record
        # discipline: the first previous artifact is preserved).
        components = fhs.system_components_dir(sim)
        manifest = components / "mesh-node.yaml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(
                sha, hashlib.sha256(upgraded.read_bytes()).hexdigest()
            ),
            encoding="utf-8",
        )
        _, _lines = si.install_system_binary("mesh-node", upgraded, sim)
        assert backup.read_bytes() == tampered
        assert slot.read_bytes() == upgraded.read_bytes()
        # Security audit 2026-10-30 (accept-after-fix): the backup carries
        # UNVERIFIED bytes — it lands owner-only 0600, never the slot's
        # inherited executable 0755.
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        by_path = {a["path"]: a for a in read_system_state()["artifacts"]}
        assert by_path[str(slot)]["status"] == "created"

    def test_uninstall_removes_the_slot_and_the_bin_root(
        self, sim: Path, seams: Seam, binary_child: tuple[Path, Path, str]
    ) -> None:
        _, slot, _ = binary_child
        install_system()
        # SY-09: the operator manifest is foreign content to the recorded
        # tree — the operator removes it before the exact inverse.
        (fhs.system_components_dir(sim) / "mesh-node.yaml").unlink()
        uninstall_system()
        assert not slot.exists()
        assert not fhs.system_binary_bin_root(sim).exists()

    def test_verb_requires_an_installed_system_profile(self, sim: Path, tmp_path: Path) -> None:
        source = tmp_path / "mesh-node"
        source.write_bytes(b"\x7fELF orphan payload")
        with pytest.raises(SystemInstallError, match="system profile is not installed"):
            si.install_system_binary("mesh-node", source, sim)

    def test_verb_refuses_a_non_binary_child(self, sim: Path, seams: Seam, tmp_path: Path) -> None:
        install_system()  # board/metrics installed; metrics is a python child
        source = tmp_path / "metrics-bin"
        source.write_bytes(b"\x7fELF not for metrics")
        with pytest.raises(SystemInstallError, match="not a binary child"):
            si.install_system_binary("metrics", source, sim)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root gate leg: run unprivileged")
    def test_verb_refuses_the_real_prefix_without_root(self) -> None:
        with pytest.raises(SystemInstallError, match="sudo vesma install"):
            si.install_system_binary("mesh-node", Path("/dev/null"))


# ── Incident 9e468b43 (2026-12-27, P1): harden-before-validate ────────


class TestHardenAfterValidateIncident9e468b43:
    """The per-component verb (`vesma service components install`) used
    to run the user-plane canonical-dir hardening BEFORE the binary
    validation: a hash-refused install still clamped
    /etc/vesma/components.d 0750→0700 and the vesma-GROUP service account
    lost manifest read access (supervisor Permission-denied loop,
    StartLimitBurst; restored by hand with chmod 750).

    Pins: (1) a refusing install leaves the filesystem in its pre-state
    — the FHS slots keep the manifest's 0750 root:vesma modes (group r-x
    is how the service account reads manifests); (2) a successful
    install keeps 0750 on the root:vesma dirs — NEVER the user-plane
    0700 (the slots are the system installer's zone, the same rule
    doctor DR-01 applies).
    """

    @pytest.fixture
    def binary_child(self, sim: Path, tmp_path: Path) -> tuple[Path, Path, str]:
        """A source artifact outside the conffile zone + its sha + the
        manifest in the system components.d (launch.binary.path absolute)
        — same shape as TestSystemBinaryMaterialization's fixture."""
        source_dir = tmp_path / "artifacts"
        source_dir.mkdir()
        source = source_dir / "mesh-node"
        source.write_bytes(b"\x7fELF system fake payload")
        sha = hashlib.sha256(source.read_bytes()).hexdigest()
        components = fhs.system_components_dir(sim)
        components.mkdir(parents=True, exist_ok=True)
        _write_binary_child_manifest(components, "mesh-node", sha, binary_path=str(source))
        return source, fhs.system_binary_artifact("mesh-node", sim), sha

    def test_hash_refusal_leaves_the_fhs_slots_in_pre_state(
        self,
        sim: Path,
        seams: Seam,
        binary_child: tuple[Path, Path, str],
        isolated_home: Path,
        tmp_path: Path,
    ) -> None:
        _, slot, _ = binary_child
        install_system()
        # Drift the slot off its pin (the incident shape: the slot holds
        # the old artifact, the operator offers a new one, the pin pins
        # neither) — the verb must resolve and hash the source.
        slot.write_bytes(b"\x7fELF tampered")
        components = fhs.system_components_dir(sim)
        env_dir = fhs.system_env_dir(sim)
        mode_before = stat.S_IMODE(components.stat().st_mode)
        assert mode_before == 0o750  # the FHS manifest value (DR-15's zone)
        bad = tmp_path / "mesh-node-wrong"
        bad.write_bytes(b"\x7fELF wrong bytes")
        with pytest.raises(InstallError, match="hash mismatch"):
            install_component("mesh-node", binary=bad)
        assert stat.S_IMODE(components.stat().st_mode) == mode_before, (
            "a refusing install must not chmod the system components.d"
        )
        assert stat.S_IMODE(components.stat().st_mode) == 0o750
        assert stat.S_IMODE(env_dir.stat().st_mode) == 0o750
        assert slot.read_bytes() == b"\x7fELF tampered", "the slot is untouched too"

    def test_successful_component_install_keeps_fhs_0750(
        self,
        sim: Path,
        seams: Seam,
        binary_child: tuple[Path, Path, str],
        isolated_home: Path,
        tmp_path: Path,
    ) -> None:
        _, slot, sha = binary_child
        install_system()
        upgraded = tmp_path / "mesh-node-upgraded"
        upgraded.write_bytes(b"\x7fELF upgraded payload")
        slot.write_bytes(b"\x7fELF tampered")  # force the replace path
        manifest_path = fhs.system_components_dir(sim) / "mesh-node.yaml"
        manifest_path.write_text(
            manifest_path.read_text(encoding="utf-8").replace(
                sha, hashlib.sha256(upgraded.read_bytes()).hexdigest()
            ),
            encoding="utf-8",
        )
        install_component("mesh-node", binary=upgraded)
        assert slot.read_bytes() == upgraded.read_bytes()
        assert stat.S_IMODE(slot.stat().st_mode) == 0o755
        # The root:vesma dirs keep their manifest modes: 0750, group r-x
        # — not the user-plane 0700 the old harden-first order clamped.
        assert stat.S_IMODE(fhs.system_components_dir(sim).stat().st_mode) == 0o750
        assert stat.S_IMODE(fhs.system_config_root(sim).stat().st_mode) == 0o750
        assert stat.S_IMODE(fhs.system_env_dir(sim).stat().st_mode) == 0o750


# ── ADR-0058 fix-13: the TOCTOU re-check pin (pure-stamp flip) ────────


class TestPureStampToctouRecheck:
    """The two-phase uninstall re-checks the pure-stamp verdict on the
    FRESH bytes immediately before the unlink (symmetric to the adopt
    sha re-check): a verdict that flips between validate and mutate is
    operator data that appeared mid-run — loud refusal, NOTHING touched."""

    def test_verdict_flip_between_phases_refuses_loud(
        self, sim: Path, seams: Seam, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = sim / "etc/vesma/config.yaml"
        install_system()
        assert config.is_file()
        state_before = (sim / "var/lib/vesma/install-state.yaml").read_bytes()

        # phase 1 sees a pure stamp (the real verdict)...
        real = si.port_inventory.is_pure_port_stamp
        assert real(config) is True

        flip = {"n": 0}

        def _flip_after_first_use(path: Path) -> bool:
            """Pure on the FIRST (validate) call, foreign on the SECOND
            (the pre-unlink re-check) — the injected mid-run flip."""
            flip["n"] += 1
            return real(path) if flip["n"] <= 1 else False

        monkeypatch.setattr(si.port_inventory, "is_pure_port_stamp", _flip_after_first_use)
        with pytest.raises(SystemInstallError) as excinfo:
            uninstall_system()
        message = str(excinfo.value)
        assert "changed between validation and removal" in message
        # NOTHING was removed: the conffile and the recorded tree survive
        assert config.is_file()
        assert (sim / "var/lib/vesma/install-state.yaml").read_bytes() == state_before


# ── ADR-0058 fix round 2 (Security F-2): the system leg demands ───────
# ── registry corroboration for the preflight self-skip               ──


class TestSystemPreflightConfirmationWiring:
    """The SYSTEM leg's live preflight passes ``confirm_scope="system"``:
    a holder answering with the data root's own id skips the gate only
    when the root-written registry corroborates it (the judge half of
    the same rule is pinned in tests/test_instance_registry.py)."""

    def test_resolve_surfaces_demands_registry_confirmation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Section:
            def __init__(self, **kw: Any) -> None:
                self.__dict__.update(kw)

        class _Settings:
            api = _Section(port=8787, host="127.0.0.1")
            mcp = _Section(front=_Section(port=8790))
            mesh = _Section(enabled=False, tcp=_Section(enabled=False, port=8790, bind="127.0.0.1"))

        recorded: dict[str, Any] = {}
        monkeypatch.setattr(si, "load_settings", lambda *_a, **_k: _Settings())

        def fake_preflight(
            surfaces: Any,
            *,
            own_instance_id: str | None = None,
            confirm_scope: str | None = None,
        ) -> list[str]:
            recorded["own_instance_id"] = own_instance_id
            recorded["confirm_scope"] = confirm_scope
            return []

        monkeypatch.setattr(si.port_inventory, "preflight_inventory", fake_preflight)
        _surfaces, gate_lines = si._resolve_system_port_surfaces(
            tmp_path / "config.yaml", own_instance_id="sysown1"
        )
        assert gate_lines == []
        assert recorded["own_instance_id"] == "sysown1"
        assert recorded["confirm_scope"] == "system"


# ── ADR-0058 §3 QA pins (fix round 2): the SYSTEM judge + claim leg ───


class TestSystemJudgeAndClaimPins:
    """The SYSTEM installer's judge + claim are load-bearing (ADR-0058
    §3, fix wave): before this class existed, deleting either leg broke
    NO test. Two pins:

    (a) a foreign LIVE holder — a REAL loopback HTTP ``/health`` answering
        a foreign ``X-Vesma-Instance-Id`` (the user-leg busy_instance
        pattern), judge re-armed from the suite-wide autouse stub —
        refuses ``install_system`` loudly, naming the holder id, BEFORE
        the first tree mutation;
    (b) a completed install leaves a claim row in the SYSTEM registry
        carrying the FULL stamped port inventory.
    """

    @pytest.fixture
    def real_judge(self, no_claim_judge_probes: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
        """Re-arm the REAL find_conflicts for judge pins (the suite-wide
        autouse stub answers no-conflicts for installer wiring tests)."""
        from vesma.service import instance_registry as reg

        monkeypatch.setattr(reg, "find_conflicts", no_claim_judge_probes)
        return no_claim_judge_probes

    @pytest.fixture
    def real_holder(self) -> Any:
        """A REAL loopback HTTP server answering /health with a foreign
        instance id — the judge's identity probe must attribute it
        end-to-end (no fake seams on this path)."""
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from vesma.service.instance import INSTANCE_HEADER

        holder_id = "sysforeign1"

        class _Health(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path != "/health":
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header(INSTANCE_HEADER, holder_id)
                self.end_headers()
                self.wfile.write(b'{"status": "ok"}')

            def log_message(self, *args: Any) -> None:  # silence the test log
                return

        server = HTTPServer(("127.0.0.1", 0), _Health)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield int(server.server_address[1]), holder_id
        server.shutdown()
        server.server_close()

    @staticmethod
    def _foreign_claim(port: int) -> Any:
        """A USER-scope claim already holding ``port`` — the judge
        searches BOTH scopes (the 2026-12-17 incident was cross-scope)."""
        from vesma.service.instance_registry import InstanceClaim, claim

        claim(
            InstanceClaim(
                instance_id="victim9",
                profile="user",
                home="/opt/other-profile",
                ports=(port,),
                unit="vesma-other.service",
                scope="user",
                updated_at="2026-12-17T00:00:00+00:00",
            )
        )

    def test_foreign_live_holder_refuses_system_install(
        self,
        sim: Path,
        seams: Seam,
        real_judge: Any,
        real_holder: Any,
    ) -> None:
        port, holder_id = real_holder
        # The system inventory resolves from the FHS conffile: pre-stamp a
        # FREE dynamic api port so the foreign claim's port intersects it
        # (canon ports stay untouched — a dev box may run vesma on them).
        config = sim / "etc/vesma/config.yaml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f"api: {{port: {port}}}\n", encoding="utf-8")
        self._foreign_claim(port)
        with pytest.raises(SystemInstallError) as excinfo:
            install_system()
        message = str(excinfo.value)
        assert holder_id in message  # the holder is NAMED
        assert "refusing to install" in message
        assert "status --all" in message  # the diagnosis advice
        # the refusal lands BEFORE the first tree mutation
        assert not (sim / "var/lib/vesma/install-state.yaml").exists()
        assert not (sim / "usr/local/lib/sysusers.d").exists()

    def test_install_records_system_claim_with_full_inventory(self, sim: Path, seams: Seam) -> None:
        from vesma.service import instance_registry as reg

        result = install_system()
        assert any(
            line.startswith("claim: recorded in the system registry") for line in result.lines
        )
        assert reg.system_registry_path().is_file()  # the SYSTEM registry, under sim
        state = reg.load_claims()
        rows = [row for row in state.claims if row.scope == "system"]
        assert len(rows) == 1
        row = rows[0]
        assert row.profile == "system"
        assert row.unit == "vesma.service"
        assert row.home == str(sim / "var/lib/vesma")
        assert row.instance_id != ""  # minted/reused through the canonical mint
        # the FULL stamped inventory — every surface lands in the claim:
        assert row.ports == (8787, 8790)
        assert tuple(sorted(set(result.ports))) == row.ports
