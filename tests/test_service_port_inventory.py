"""Installer port inventory (ADR-0058 Now-P0a, §1) — the port-war gate.

Pins, per the archcom gate (ADR-0058 Now-P0a: a repeat PROD/system
configuration sharing ANY port must be impossible silently):

- the inventory composition: ``api`` and ``mcp.front`` probed always,
  ``mesh.tcp`` probed ONLY when the leg is enabled (the documented
  coexistence «front on 8790, mesh.tcp off» stays legal), every VALUE
  stamped regardless;
- the live probe: a confirmed-busy port refuses LOUDLY (role + port +
  holder + the ``vesma service status --all`` advice), reusing the
  pinned :func:`vesma.service.instance.preflight_api_port` mechanics
  against REAL loopback sockets;
- the stamp: idempotent (matching values never rewrite), merging
  (operator keys preserved), backed up (``.bak-ports-<ts>``) on a real
  change, refusing foreign document shapes;
- the wiring: both installers run the gate BEFORE the tree mutations
  and refuse as their own typed errors.

The suite-wide ``no_host_port_probe`` autouse stub (conftest) keeps the
installer tests host-independent; the socket-level pins here re-arm the
real probe via the yielded seam.
"""

from __future__ import annotations

import socket
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml

from vesma.service import fhs, layout
from vesma.service import port_inventory as pi
from vesma.service.install import InstallError, install
from vesma.service.system_install import (
    SystemInstallError,
    install_system,
    read_system_state,
    uninstall_system,
)

# ── helpers ───────────────────────────────────────────────────────────


class _Section:
    """Duck-typed config section (attribute bag)."""

    def __init__(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            setattr(self, key, value)


class _Settings:
    """Minimal duck-typed Settings (the inventory reads three sections)."""

    def __init__(
        self,
        api_port: int = 8787,
        api_host: str = "127.0.0.1",
        mesh_enabled: bool = False,
        tcp_enabled: bool = False,
        tcp_port: int = 8790,
        tcp_bind: str = "127.0.0.1",
        front_port: int = 8790,
    ) -> None:
        self.api = _Section(port=api_port, host=api_host)
        self.mesh = _Section(enabled=mesh_enabled)
        self.mesh.tcp = _Section(enabled=tcp_enabled, port=tcp_port, bind=tcp_bind)
        self.mcp = _Section()
        self.mcp.front = _Section(port=front_port)


def _surface(
    role: str, port: int, *, probe: bool = True, host: str = "127.0.0.1"
) -> pi.PortSurface:
    keys = {
        "api": ("api", "port"),
        "mesh.tcp": ("mesh", "tcp", "port"),
        "mcp.front": ("mcp", "front", "port"),
    }[role]
    return pi.PortSurface(role=role, config_keys=keys, port=port, host=host, probe=probe)


def _free_loopback_port() -> int:
    """A currently-free loopback port (bind(0) → close): canon ports are
    NOT used — a dev box running vesma itself would answer them."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _raise_port_error(message: str) -> Any:
    """A refusing fake for the installer-path probe seam."""

    def refuse(surfaces: tuple[pi.PortSurface, ...], **_: Any) -> None:
        raise pi.PortInventoryError(message)

    return refuse


@pytest.fixture
def occupied_port() -> tuple[int, socket.socket]:
    """A REAL loopback listener — the probe must see it as busy."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    return int(listener.getsockname()[1]), listener


@pytest.fixture
def real_probe(
    no_host_port_probe: Any,  # the seam yields the real implementation
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """Re-arm the REAL probe for socket-level pins (LIFO-safe over the
    suite-wide autouse stub)."""
    monkeypatch.setattr(pi, "preflight_inventory", no_host_port_probe)
    return no_host_port_probe


# ── inventory composition ─────────────────────────────────────────────


class TestInventoryComposition:
    def test_api_and_front_always_probed(self) -> None:
        surfaces = pi.inventory_ports(_Settings())
        by_role = {s.role: s for s in surfaces}
        assert by_role["api"].probe is True
        assert by_role["mcp.front"].probe is True
        assert by_role["api"].port == 8787

    def test_mesh_tcp_probed_only_when_enabled(self) -> None:
        off = {s.role: s for s in pi.inventory_ports(_Settings())}
        assert off["mesh.tcp"].probe is False  # leg disabled — no port is bound
        on = {s.role: s for s in pi.inventory_ports(_Settings(mesh_enabled=True, tcp_enabled=True))}
        assert on["mesh.tcp"].probe is True

    def test_every_value_stamped_regardless_of_probe(self) -> None:
        # The disabled mesh.tcp leg carries NO probe but IS stamped: the
        # explicit inventory line exists for the day the leg is enabled.
        surfaces = pi.inventory_ports(_Settings(tcp_port=8791))
        mesh = next(s for s in surfaces if s.role == "mesh.tcp")
        assert (mesh.probe, mesh.port) == (False, 8791)

    @pytest.mark.parametrize(
        ("host", "probed"),
        [
            ("", "127.0.0.1"),  # unset bind → wildcard default
            ("0.0.0.0", "127.0.0.1"),  # IPv4 any
            ("::", "127.0.0.1"),  # IPv6 any
            ("*", "127.0.0.1"),  # shorthand any
            ("192.168.1.10", "192.168.1.10"),  # passthrough — a real host is probed as-is
        ],
    )
    def test_wildcard_bind_probes_loopback(self, host: str, probed: str) -> None:
        # Guardrail for the nosec B104 on the sentinel comparison: every
        # wildcard spelling probes loopback, a real host probes unchanged.
        surface = _surface("api", 8787, host=host)
        assert surface.probe_host == probed
        assert surface.config_key == "api.port"

    def test_default_inventory_is_exactly_three_roles_no_tls_front(self) -> None:
        """QA pin (fix round 2): the DEFAULT inventory carries exactly the
        three vesma-owned roles — api, mesh.tcp, mcp.front. The foreign
        ``tls-front`` surface (``vesmaro-tls-front`` — another product's
        port) is NEVER part of the inventory: the installer stamps THREE
        ports (ADR-0058 §1 amendment)."""
        roles = [s.role for s in pi.inventory_ports(_Settings())]
        assert sorted(roles) == ["api", "mcp.front", "mesh.tcp"]
        assert "tls-front" not in roles


# ── the live probe (real sockets) ─────────────────────────────────────


class TestPreflightInventory:
    def test_free_ports_pass(self, real_probe: Any) -> None:
        real_probe(
            (_surface("api", _free_loopback_port()), _surface("mcp.front", _free_loopback_port()))
        )

    def test_busy_port_refuses_loud_with_role_port_and_advice(
        self, real_probe: Any, occupied_port: tuple[int, socket.socket]
    ) -> None:
        port, listener = occupied_port
        with pytest.raises(pi.PortInventoryError) as excinfo:
            real_probe((_surface("mcp.front", port),))
        listener.close()
        message = str(excinfo.value)
        assert "mcp.front" in message  # the SURFACE role, not just "a port"
        assert str(port) in message
        assert "vesma service status --all" in message
        assert "another process holds" in message  # unattributed holder named honestly

    def test_disabled_surface_is_not_probed(
        self, real_probe: Any, occupied_port: tuple[int, socket.socket]
    ) -> None:
        port, listener = occupied_port
        real_probe((_surface("mesh.tcp", port, probe=False),))  # no refusal
        listener.close()

    def test_port_zero_never_probed(self, real_probe: Any) -> None:
        real_probe((_surface("api", 0),))

    def test_unknown_confirm_scope_raises_before_any_probe(
        self, real_probe: Any, occupied_port: tuple[int, socket.socket]
    ) -> None:
        """Quality QF-2 (cascade round 3, pinned round 4): the pinned
        corroboration gate accepts only ``confirm_scope=None|"system"``
        — a typo'd scope raises ValueError naming the bad value BEFORE
        any probe runs (an occupied port here must surface the ValueError,
        never the busy-port refusal: the gate was never armed)."""
        port, listener = occupied_port
        with pytest.raises(ValueError, match="unknown confirm_scope"):
            real_probe((_surface("api", port),), confirm_scope="user")
        listener.close()


# ── the stamp ─────────────────────────────────────────────────────────


class TestStampPorts:
    def test_fresh_config_created_0600_with_inventory(self, tmp_path: Path) -> None:
        target = tmp_path / "config.yaml"
        lines = pi.stamp_ports(pi.inventory_ports(_Settings()), target)
        assert target.is_file()
        assert (target.stat().st_mode & 0o777) == 0o600
        assert yaml.safe_load(target.read_text(encoding="utf-8")) == {
            "api": {"port": 8787},
            "mcp": {"front": {"port": 8790}},
            "mesh": {"tcp": {"port": 8790}},
        }
        assert any("ports: stamped" in line for line in lines)
        assert not any("backup" in line for line in lines)

    def test_merge_preserves_operator_keys(self, tmp_path: Path) -> None:
        target = tmp_path / "config.yaml"
        target.write_text(
            "api:\n  host: 0.0.0.0\n  port: 9001\nlogging:\n  level: INFO\n",
            encoding="utf-8",
        )
        pi.stamp_ports(pi.inventory_ports(_Settings(api_port=9001)), target)
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
        assert data["api"] == {"host": "0.0.0.0", "port": 9001}  # host kept, port kept
        assert data["logging"] == {"level": "INFO"}  # foreign section intact
        assert data["mesh"]["tcp"]["port"] == 8790  # inventory added around it

    def test_matching_values_never_rewrite(self, tmp_path: Path) -> None:
        target = tmp_path / "config.yaml"
        target.write_text(
            "# operator comments survive\n"
            "api: {port: 8787}\n"
            "mesh: {tcp: {port: 8790}}\n"
            "mcp: {front: {port: 8790}}\n",
            encoding="utf-8",
        )
        before = target.read_bytes()
        lines = pi.stamp_ports(pi.inventory_ports(_Settings()), target)
        assert target.read_bytes() == before  # byte-identical — no comment loss
        assert any("already stamped" in line for line in lines)
        assert not list(tmp_path.glob("*.bak-ports-*"))

    def test_missing_inventory_key_counts_as_change(self, tmp_path: Path) -> None:
        # A config carrying only SOME of the inventory is rewritten: the
        # stamp must leave the full explicit inventory behind.
        target = tmp_path / "config.yaml"
        target.write_text("api: {port: 8787}\n", encoding="utf-8")
        lines = pi.stamp_ports(pi.inventory_ports(_Settings()), target)
        assert any("changed:" in line for line in lines)
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
        assert data["mesh"]["tcp"]["port"] == 8790

    def test_change_backs_up_previous_bytes(self, tmp_path: Path) -> None:
        target = tmp_path / "config.yaml"
        target.write_text("api: {port: 8787}\nmesh: {tcp: {port: 8790}}\n", encoding="utf-8")
        before = target.read_bytes()
        pi.stamp_ports(pi.inventory_ports(_Settings(front_port=9002)), target)
        backups = list(tmp_path.glob("config.yaml.bak-ports-*"))
        assert len(backups) == 1
        assert backups[0].read_bytes() == before
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
        assert data["mcp"]["front"]["port"] == 9002

    def test_non_mapping_document_refused(self, tmp_path: Path) -> None:
        target = tmp_path / "config.yaml"
        target.write_text("- just\n- a\n- list\n", encoding="utf-8")
        with pytest.raises(pi.PortInventoryError, match="not a mapping"):
            pi.stamp_ports(pi.inventory_ports(_Settings()), target)

    def test_scalar_collision_on_inventory_path_refused(self, tmp_path: Path) -> None:
        target = tmp_path / "config.yaml"
        target.write_text("mesh: true\n", encoding="utf-8")
        with pytest.raises(pi.PortInventoryError, match="non-mapping value"):
            pi.stamp_ports(pi.inventory_ports(_Settings()), target)

    def test_finalize_hook_runs_on_file_and_backup(self, tmp_path: Path) -> None:
        target = tmp_path / "config.yaml"
        target.write_text("api: {port: 8787}\n", encoding="utf-8")
        finalized: list[str] = []
        pi.stamp_ports(
            pi.inventory_ports(_Settings(front_port=9002)),
            target,
            finalize=lambda path: finalized.append(path.name),
        )
        backups = {p.name for p in tmp_path.glob("config.yaml.bak-ports-*")}
        assert len(backups) == 1
        assert set(finalized) == {"config.yaml"} | backups


# ── the wiring (both installers) ──────────────────────────────────────


def _fake_venv(manifest: Any, report: list[str]) -> Path:
    """The pip/uv-free venv leg (the test_service_install precedent)."""
    venv_dir = layout.component_venv_dir(manifest.name)
    venv_dir.mkdir(parents=True, exist_ok=True)
    bin_dir = venv_dir / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "python").write_text("#!/bin/true\n", encoding="utf-8")
    report.append(f"venv: {manifest.name} -> {venv_dir} (fake)")
    return venv_dir


class TestInstallerWiring:
    @pytest.fixture(autouse=True)
    def _no_systemd(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from vesma.service import install as install_mod

        monkeypatch.setattr(install_mod, "_daemon_reload", lambda: "ok (stubbed)")
        monkeypatch.setattr(
            install_mod, "_systemctl_user", lambda args: f"ok (stubbed: {' '.join(args)})"
        )
        monkeypatch.setattr(install_mod, "_install_component_venv", _fake_venv)

    def test_user_install_stamps_profile_config(self) -> None:
        result = install()
        config = layout.home() / ".vesma" / "config.yaml"
        assert config.is_file()
        data = yaml.safe_load(config.read_text(encoding="utf-8"))
        assert data["api"]["port"] == 8787
        assert any(line.startswith("ports: stamped") for line in result.lines)

    def test_busy_api_port_refuses_user_install(
        self, monkeypatch: pytest.MonkeyPatch, occupied_port: tuple[int, socket.socket]
    ) -> None:
        port, listener = occupied_port
        monkeypatch.setattr(
            pi,
            "preflight_inventory",
            _raise_port_error(f"api port {port} is already occupied — loud refusal"),
        )
        with pytest.raises(InstallError) as excinfo:
            install()
        listener.close()
        assert "occupied" in str(excinfo.value)

    def test_busy_port_refuses_system_install_before_mutations(
        self, sim: Path, seams: _Seam, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The refusal must land BEFORE the first tree mutation: no
        # install-state, no sysusers fragment.
        monkeypatch.setattr(
            pi,
            "preflight_inventory",
            _raise_port_error("mesh.tcp port 8790 is already occupied — loud refusal"),
        )
        with pytest.raises(SystemInstallError, match="occupied"):
            install_system()
        assert not (sim / "var/lib/vesma/install-state.yaml").exists()
        assert not (sim / "usr/local/lib/sysusers.d").exists()

    def test_system_install_stamps_conffile_with_manifest_mode(
        self, sim: Path, seams: _Seam
    ) -> None:
        install_system()
        config = sim / "etc/vesma/config.yaml"
        assert config.is_file()
        data = yaml.safe_load(config.read_text(encoding="utf-8"))
        assert data == {
            "api": {"port": 8787},
            "mcp": {"front": {"port": 8790}},
            "mesh": {"tcp": {"port": 8790}},
        }
        # conffile-zone discipline: the manifest's 0640.
        assert stat.S_IMODE(config.stat().st_mode) == 0o640
        assert read_system_state() is not None  # install-state written after the stamp

    def test_system_reinstall_is_config_idempotent(self, sim: Path, seams: _Seam) -> None:
        install_system()
        config = sim / "etc/vesma/config.yaml"
        before = config.read_bytes()
        install_system()
        assert config.read_bytes() == before  # no backup churn on re-run
        assert not list(config.parent.glob("config.yaml.bak-ports-*"))

    def test_pure_stamp_file_recognized(self, sim: Path, seams: _Seam) -> None:
        install_system()
        assert pi.is_pure_port_stamp(sim / "etc/vesma/config.yaml") is True

    def test_operator_extended_config_is_not_pure(self, sim: Path, seams: _Seam) -> None:
        # Any operator edit (a value or a section) keeps the file under
        # the foreign-content refusal — never silently removed.
        config = sim / "etc/vesma/config.yaml"
        install_system()
        config.write_text(
            config.read_text(encoding="utf-8") + "logging:\n  level: INFO\n",
            encoding="utf-8",
        )
        assert pi.is_pure_port_stamp(config) is False
        with pytest.raises(SystemInstallError, match="foreign content"):
            uninstall_system()

    def test_operator_port_value_edit_is_not_pure(self, sim: Path, seams: _Seam) -> None:
        config = sim / "etc/vesma/config.yaml"
        install_system()
        config.write_text(
            config.read_text(encoding="utf-8").replace("port: 8787", "port: 9001"),
            encoding="utf-8",
        )
        assert pi.is_pure_port_stamp(config) is False

    def test_merged_config_carries_no_marker(self, tmp_path: Path) -> None:
        # A merge into an operator config is MIXED authorship — the
        # provenance marker must never claim it.
        target = tmp_path / "config.yaml"
        target.write_text("logging: {level: INFO}\n", encoding="utf-8")
        pi.stamp_ports(pi.inventory_ports(_Settings()), target)
        text = target.read_text(encoding="utf-8")
        assert pi.PORT_STAMP_MARKER not in text
        assert pi.is_pure_port_stamp(target) is False

    def test_uninstall_removes_the_pure_stamp_with_the_tree(self, sim: Path, seams: _Seam) -> None:
        install_system()
        assert (sim / "etc/vesma/config.yaml").is_file()
        uninstall_system()
        # The exact inverse: the installer-authored stamp leaves with the
        # conffile zone; no config.yaml orphan remains.
        assert not (sim / "etc/vesma/config.yaml").exists()
        assert not (sim / "etc/vesma").exists()


# ── the SYSTEM dest-dir sim (the test_service_system_install shape) ────


class _Seam:
    def __init__(self) -> None:
        self.venvs: list[Path] = []
        self.sysusers: list[Path] = []
        self.systemctl: list[list[str]] = []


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
def seams(monkeypatch: pytest.MonkeyPatch) -> _Seam:
    """Stub every SYSTEM installer subprocess seam."""
    from vesma.service import system_install as si

    record = _Seam()

    def fake_materialize(
        venv_dir: Path,
        requirements: tuple[str, ...],
        mode: int,
        *,
        env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        from vesma import __version__

        record.venvs.append(venv_dir)
        (venv_dir / "bin").mkdir(parents=True)
        (venv_dir / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
        (venv_dir / "bin" / "vesma").write_text("#!/bin/sh\n", encoding="utf-8")
        return {"vesma": __version__}

    monkeypatch.setattr(
        si, "_apply_sysusers", lambda fragment: record.sysusers.append(fragment) or "ok (stub)"
    )
    monkeypatch.setattr(
        si, "_systemctl_system", lambda args: record.systemctl.append(args) or "ok (stub)"
    )
    monkeypatch.setattr(si, "_materialize_venv", fake_materialize)
    return record


# ── the idempotent re-install gate (ADR-0058 §3, fix wave) ────────────


class TestPreflightSelfReinstall:
    """A holder answering the identity probe with the TARGET profile's
    own persisted id is the profile itself — the gate passes (the
    install regenerates over the live instance); any other holder
    refuses as before."""

    @pytest.fixture
    def real_gate(self, no_host_port_probe: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """Re-arm the REAL preflight_inventory (the suite-wide autouse
        stub keeps installer wiring tests off the host ports)."""
        monkeypatch.setattr(pi, "preflight_inventory", no_host_port_probe)

    @pytest.fixture
    def busy_preflight(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The TCP half answers BUSY without touching real sockets."""
        from vesma.service.instance import EndpointBusyError

        monkeypatch.setattr(
            pi,
            "preflight_api_port",
            lambda host, port, **_: (_ for _ in ()).throw(
                EndpointBusyError(
                    f"API port conflict: a live vesma instance answered on http://{host}:{port}"
                )
            ),
        )

    def test_own_live_instance_passes_the_gate(
        self,
        real_gate: None,
        busy_preflight: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "vesma.service.instance.identify_http_holder",
            lambda host, port, **_: "mine123",
        )
        skipped = pi.preflight_inventory((_surface("api", 8787),), own_instance_id="mine123")
        assert skipped == [
            "ports: api 8787 answers as THIS profile's instance (mine123) — "
            "self re-install, gate passed"
        ]

    def test_foreign_holder_refuses_despite_own_id(
        self,
        real_gate: None,
        busy_preflight: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "vesma.service.instance.identify_http_holder",
            lambda host, port, **_: "zzz999",
        )
        with pytest.raises(pi.PortInventoryError, match="occupied"):
            pi.preflight_inventory((_surface("api", 8787),), own_instance_id="mine123")

    def test_unidentified_holder_refuses_despite_own_id(
        self,
        real_gate: None,
        busy_preflight: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "vesma.service.instance.identify_http_holder",
            lambda host, port, **_: None,
        )
        with pytest.raises(pi.PortInventoryError, match="occupied"):
            pi.preflight_inventory((_surface("api", 8787),), own_instance_id="mine123")

    def test_no_own_id_keeps_the_strict_gate(
        self,
        real_gate: None,
        busy_preflight: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "vesma.service.instance.identify_http_holder",
            lambda host, port, **_: "anyone",
        )
        with pytest.raises(pi.PortInventoryError, match="occupied"):
            pi.preflight_inventory((_surface("api", 8787),))


# ── the SYSTEM self-skip confirmation (fix round 2, Security F-2) ─────


class TestPreflightSystemConfirmation:
    """``confirm_scope="system"``: the SYSTEM leg's self-skip fires only
    when the root-written system registry corroborates the id — a
    same-uid squatter can mint a matching id file, never a registry row.
    The USER scope passes no ``confirm_scope`` (same-uid registry, the
    plain id match stays the rule — the documented difference)."""

    @pytest.fixture
    def real_gate(self, no_host_port_probe: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(pi, "preflight_inventory", no_host_port_probe)

    @pytest.fixture
    def busy_preflight(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from vesma.service.instance import EndpointBusyError

        monkeypatch.setattr(
            pi,
            "preflight_api_port",
            lambda host, port, **_: (_ for _ in ()).throw(
                EndpointBusyError("API port conflict: a live vesma instance answered")
            ),
        )

    @pytest.fixture
    def hermetic_system_registry(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        system_file = tmp_path / "system-state" / "instances.json"
        monkeypatch.setattr(
            "vesma.service.instance_registry.system_registry_path",
            lambda prefix=None: system_file,
            raising=False,
        )
        return system_file

    def _owning_system_claim(self, system_file: Path) -> None:
        from vesma.service.instance_registry import InstanceClaim, claim

        claim(
            InstanceClaim(
                instance_id="mine123",
                profile="system",
                home="/var/lib/vesma",
                ports=(8787,),
                unit="vesma.service",
                scope="system",
                updated_at="2026-12-17T00:00:00+00:00",
            )
        )
        assert system_file.exists()

    def test_unconfirmed_system_self_answer_refuses(
        self,
        real_gate: None,
        busy_preflight: None,
        hermetic_system_registry: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The finding's pin: holder with the RIGHT id, NO claim row →
        the busy-port refusal names the missing confirmation."""
        monkeypatch.setattr(
            "vesma.service.instance.identify_http_holder",
            lambda host, port, **_: "mine123",
        )
        with pytest.raises(pi.PortInventoryError, match="no claim row"):
            pi.preflight_inventory(
                (_surface("api", 8787),), own_instance_id="mine123", confirm_scope="system"
            )

    def test_confirmed_system_self_answer_passes(
        self,
        real_gate: None,
        busy_preflight: None,
        hermetic_system_registry: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._owning_system_claim(hermetic_system_registry)
        monkeypatch.setattr(
            "vesma.service.instance.identify_http_holder",
            lambda host, port, **_: "mine123",
        )
        skipped = pi.preflight_inventory(
            (_surface("api", 8787),), own_instance_id="mine123", confirm_scope="system"
        )
        assert skipped == [
            "ports: api 8787 answers as THIS profile's instance (mine123) — "
            "self re-install, gate passed"
        ]

    def test_user_scope_still_needs_no_confirmation(
        self,
        real_gate: None,
        busy_preflight: None,
        hermetic_system_registry: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "vesma.service.instance.identify_http_holder",
            lambda host, port, **_: "mine123",
        )
        skipped = pi.preflight_inventory((_surface("api", 8787),), own_instance_id="mine123")
        assert skipped  # no confirm_scope → the plain id match rules


# ── the pure-stamp verdict discipline (ADR-0058 fix-11) ───────────────


class TestPureStampFailClosed:
    """The pure-stamp verdict must be deterministic (no env drift) and
    fail-closed (a broken reference never answers 'pure')."""

    def test_env_override_does_not_flip_the_verdict(
        self, sim: Path, seams: _Seam, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = sim / "etc/vesma/config.yaml"
        install_system()
        assert pi.is_pure_port_stamp(config) is True
        # the env that once shaped the Settings() anchor must not flip
        # the verdict for the SAME bytes (the validate↔mutate TOCTOU
        # flip class): the anchor is the code defaults now.
        monkeypatch.setenv("VESMA_API__PORT", "9999")
        monkeypatch.setenv("VESMA_MCP__FRONT__PORT", "8888")
        assert pi.is_pure_port_stamp(config) is True

    def test_broken_anchor_answers_false_never_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "config.yaml"
        pi.stamp_ports(pi.inventory_ports(_Settings()), target)
        # force the marker onto the file (stamp of a merged config has none)
        text = target.read_text(encoding="utf-8")
        target.write_text(f"{pi.PORT_STAMP_MARKER}\n{text}", encoding="utf-8")

        def _boom() -> Any:
            raise ValueError("injected anchor failure")

        monkeypatch.setattr(pi, "_pure_stamp_anchor", _boom)
        assert pi.is_pure_port_stamp(target) is False  # fail-closed, no raw raise
