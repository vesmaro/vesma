"""ADR-0058 Now-P0e: ``vesma service status --all`` layered discovery.

The CLI runs against fake registries (hermetic XDG state + a patched
system registry path), a faked unit scan and faked probes — no
systemctl, no live sockets. Pins: the three explicit discrepancies,
the honest ``n/a``, the exit codes, the ``--deep`` sweep and the
no-secrets output shape.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from vesma.cli.service import _scan_units, service_app
from vesma.service.instance_registry import InstanceClaim, claim


@pytest.fixture(autouse=True)
def _hermetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(
        "vesma.service.instance_registry.system_registry_path",
        lambda prefix=None: tmp_path / "system-state" / "instances.json",
        raising=False,
    )
    # The --deep sweep resolves its ports through load_settings() (fix
    # round 2): with HOME faked and VESMA_CONFIG deleted, no operator
    # config file leaks into the sweep (defaults + explicit env only).
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("VESMA_CONFIG", raising=False)
    # The 7-column table must not crop its cells at the CliRunner's
    # default 80 columns (rich reads COLUMNS dynamically per render).
    monkeypatch.setenv("COLUMNS", "250")


def _claim(
    scope: str = "user",
    home: str = "/opt/i1",
    instance_id: str = "aaa111",
    ports: tuple[int, ...] = (8787,),
    unit: str = "vesma.service",
) -> InstanceClaim:
    return InstanceClaim(
        instance_id=instance_id,
        profile=scope,
        home=home,
        ports=ports,
        unit=unit,
        scope=scope,
        updated_at="2026-12-17T00:00:00+00:00",
    )


def _listen(monkeypatch: pytest.MonkeyPatch, ports: set[int]) -> None:
    monkeypatch.setattr(
        "vesma.service.instance_registry.port_listening",
        lambda host, port, **_: port in ports,
    )


def _holder(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    # The judge and the deep sweep dial the PUBLIC identity primitive
    # (fix wave): the seam moved off the private name.
    monkeypatch.setattr(
        "vesma.service.instance.identify_http_holder",
        lambda host, port, **_: value,
    )


def _units(monkeypatch: pytest.MonkeyPatch, found: list[tuple[str, str]]) -> None:
    monkeypatch.setattr("vesma.cli.service._scan_units", lambda: (found, None))


def _run(*args: str) -> Any:
    return CliRunner().invoke(service_app, ["status", *args])


def _flat(text: str) -> str:
    """Rich wraps at the 80-column CliRunner console — collapse all
    whitespace so assertions match on logical content, not line breaks."""
    return " ".join(text.split())


class TestStatusAllLayers:
    def test_quiet_world_reports_no_discrepancies(self, monkeypatch: pytest.MonkeyPatch) -> None:
        claim(_claim(instance_id="aaa111", ports=(8787,)))
        _units(monkeypatch, [("vesma.service", "enabled")])
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "aaa111")
        result = _run("--all")
        assert result.exit_code == 0
        out = _flat(result.output)
        assert "aaa111" in out
        assert "8787" in out
        assert "/opt/i1" in out
        assert "vesma.service" in out
        assert "live (aaa111)" in out
        assert "no discrepancies" in out

    def test_unit_without_registry_claim_is_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        claim(_claim(unit="vesma.service"))
        _units(
            monkeypatch,
            [("vesma.service", "enabled"), ("vesma-core.service", "disabled")],
        )
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "aaa111")
        result = _run("--all")
        assert result.exit_code == 0
        assert "unit without a registry claim" in _flat(result.output)
        assert "vesma-core.service (disabled)" in _flat(result.output)

    def test_claim_without_live_endpoint_is_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        claim(_claim(instance_id="aaa111"))
        _units(monkeypatch, [])
        _listen(monkeypatch, set())
        result = _run("--all")
        assert result.exit_code == 0
        assert "registry claim without a live endpoint" in _flat(result.output)
        assert "aaa111" in _flat(result.output)

    def test_foreign_holder_is_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        claim(_claim(instance_id="aaa111"))
        _units(monkeypatch, [])
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "zzz999")
        result = _run("--all")
        assert result.exit_code == 0
        assert "endpoint holds a foreign instance-id" in _flat(result.output)
        assert "zzz999" in _flat(result.output)

    def test_silent_and_unidentified_rows_render(self, monkeypatch: pytest.MonkeyPatch) -> None:
        claim(_claim(instance_id="aaa111", ports=(8787,)))
        claim(_claim(instance_id="bbb222", home="/opt/i2", ports=(9001,), unit="vesma-b.service"))
        _listen(monkeypatch, {9001})  # aaa111 silent, bbb222 occupied-but-unidentified
        _holder(monkeypatch, None)
        _units(monkeypatch, [])
        result = _run("--all")
        assert result.exit_code == 0
        # status --all is READ-ONLY: silent rows render plain "silent"
        # (the judge's stale-mark write belongs to find_conflicts), and
        # an unidentified listener renders as occupied, never stale.
        assert "silent" in _flat(result.output)
        assert "occupied, unidentified (9001)" in _flat(result.output)
        assert "registry claim without a live endpoint" in _flat(result.output)
        assert "bbb222" in _flat(result.output)
        # no registry mutation happened during the diagnostic read
        from vesma.service.instance_registry import load_claims

        state = load_claims()
        assert len(state.claims) == 2
        assert state.stale_claims == ()

    def test_persisted_stale_marks_render(
        self, no_claim_judge_probes: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stale mark left by an earlier judge run (find_conflicts)
        shows up in the table as `silent (stale claim)`."""
        claim(_claim(instance_id="aaa111", ports=(8787,)))
        _listen(monkeypatch, set())
        no_claim_judge_probes([8787], scope="user")  # the judge sanitizes
        _units(monkeypatch, [])
        result = _run("--all")
        assert result.exit_code == 0
        assert "silent (stale claim)" in _flat(result.output)

    def test_empty_registry_is_honest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _units(monkeypatch, [])
        result = _run("--all")
        assert result.exit_code == 0
        assert "no instance claims recorded" in _flat(result.output)

    def test_registry_problem_line_is_surfaced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_registry = tmp_path / "state" / "vesma" / "instances.json"
        user_registry.parent.mkdir(parents=True)
        user_registry.write_text("{ not json", encoding="utf-8")
        _units(monkeypatch, [])
        result = _run("--all")
        assert result.exit_code == 0
        assert "unreadable" in _flat(result.output)


class TestStatusAllUnitScanNa:
    def test_missing_systemctl_is_honest_na(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("vesma.cli.service.shutil.which", lambda name: None)
        units, problem = _scan_units()
        assert units == []
        assert problem is not None and "n/a" in problem

    def test_silent_systemctl_failure_names_the_exit_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A container systemctl can fail with EMPTY streams (rc=1) —
        the diagnosis line must still say something usable."""
        from types import SimpleNamespace

        def _dead_systemctl(*args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(returncode=1, stdout="", stderr="")

        monkeypatch.setattr("vesma.cli.service.shutil.which", lambda name: "/usr/bin/systemctl")
        monkeypatch.setattr("vesma.cli.service.subprocess.run", _dead_systemctl)
        units, problem = _scan_units()
        assert units == []
        assert problem is not None and "exit code 1" in problem

    def test_na_problem_line_reaches_the_output(self, monkeypatch: pytest.MonkeyPatch) -> None:
        claim(_claim())
        monkeypatch.setattr(
            "vesma.cli.service._scan_units",
            lambda: ([], "unit scan: n/a (systemctl not found — no systemd)"),
        )
        _listen(monkeypatch, set())
        result = _run("--all")
        assert result.exit_code == 0
        assert "n/a" in _flat(result.output)


class TestStatusAllDeep:
    def _pin_deep_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("VESMA_API__HOST", raising=False)
        monkeypatch.delenv("VESMA_API__PORT", raising=False)
        monkeypatch.delenv("VESMA_MESH__ENABLED", raising=False)
        monkeypatch.setenv("VESMA_API__PORT", "9101")
        monkeypatch.setenv("VESMA_MESH__TCP__PORT", "9102")
        monkeypatch.setenv("VESMA_MCP__FRONT__PORT", "9103")

    def test_deep_reports_live_holder_outside_the_registry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._pin_deep_env(monkeypatch)
        claim(_claim(instance_id="aaa111", ports=(8787,)))
        _listen(monkeypatch, {8787, 9102})  # 9102 = the (unclaimed) mesh.tcp default
        _holder(monkeypatch, "hidden1")
        _units(monkeypatch, [])
        result = _run("--all", "--deep")
        assert result.exit_code == 0
        assert "live endpoint outside the registry" in _flat(result.output)
        assert "9102" in _flat(result.output)
        assert "hidden1" in _flat(result.output)

    def test_deep_resolves_ports_through_the_config_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Quality F-1 (fix round 2): --deep promises config-declared
        ports, so the sweep must resolve through load_settings() — the
        config FILE participates (the loader the installer judges with) —
        not bare Settings() (env + defaults only). An operator's
        non-default api.port in config.yaml is exactly the blind spot
        --deep exists to close: a holder on that port must be found."""
        config = tmp_path / "operator.yaml"
        config.write_text(
            "api: {port: 8999}\nmesh: {tcp: {port: 9102}}\nmcp: {front: {port: 9103}}\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("VESMA_CONFIG", str(config))
        for var in ("VESMA_API__PORT", "VESMA_MESH__TCP__PORT", "VESMA_MCP__FRONT__PORT"):
            monkeypatch.delenv(var, raising=False)
        claim(_claim(instance_id="aaa111", ports=(9102,)))
        _listen(monkeypatch, {8999})  # a holder sits on the CONFIG-declared api port
        _holder(monkeypatch, "cfgport1")
        _units(monkeypatch, [])
        result = _run("--all", "--deep")
        assert result.exit_code == 0
        out = _flat(result.output)
        assert "live endpoint outside the registry" in out
        assert "8999" in out and "cfgport1" in out
        # 9102 is claimed (aaa111) — its holder is not a deep-sweep finding
        assert out.count("live endpoint outside the registry") == 1

    def test_deep_survives_a_malformed_yaml_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Quality QF-1 (cascade round 3, pinned round 4): a hand-edited
        config.yaml that no longer PARSES (malformed YAML text) must
        degrade --deep to the honest «config unreadable» n/a line — a
        diagnostic command never dies on the operator's broken file."""
        config = tmp_path / "broken.yaml"
        config.write_text("api: {port: [unclosed\n  bad indent: ]{\n", encoding="utf-8")
        monkeypatch.setenv("VESMA_CONFIG", str(config))
        _units(monkeypatch, [])
        _listen(monkeypatch, set())
        result = _run("--all", "--deep")
        assert result.exit_code == 0, _flat(result.output)
        out = _flat(result.output)
        assert "deep sweep: n/a" in out
        assert "config unreadable" in out
        # the honest degradation, not a traceback panel
        assert "Traceback" not in out
        assert "live endpoint outside the registry" not in out

    def test_without_deep_flag_the_sweep_does_not_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._pin_deep_env(monkeypatch)
        claim(_claim(instance_id="aaa111", ports=(8787,)))
        _listen(monkeypatch, {8787, 9102})
        _holder(monkeypatch, "hidden1")
        _units(monkeypatch, [])
        result = _run("--all")
        assert result.exit_code == 0
        assert "live endpoint outside the registry" not in _flat(result.output)

    def test_deep_skips_claimed_ports(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._pin_deep_env(monkeypatch)
        claim(_claim(instance_id="aaa111", ports=(8787, 9102)))
        _listen(monkeypatch, {9102})  # live, but CLAIMED — not an outside holder
        _holder(monkeypatch, "aaa111")
        _units(monkeypatch, [])
        result = _run("--all", "--deep")
        assert result.exit_code == 0
        assert "live endpoint outside the registry" not in _flat(result.output)
        assert "no discrepancies" in _flat(result.output)


class TestStatusAllContractEdges:
    def test_all_with_component_refuses(self) -> None:
        result = _run("--all", "core")
        assert result.exit_code == 1
        assert "--all" in _flat(result.output)

    def test_all_with_socket_refuses(self) -> None:
        result = _run("--all", "--socket", "/tmp/does-not-matter.sock")
        assert result.exit_code == 1


class TestStatusAllNoSecrets:
    def test_output_stays_within_ids_ports_paths_units(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The renderer must expose ONLY ids/ports/paths/units — no
        ambient env, no token-shaped material, in any liveness state."""
        monkeypatch.setenv("VESMA_API_TOKEN", "topsecret-token-value")
        claim(_claim(instance_id="aaa111"))
        claim(_claim(instance_id="bbb222", home="/opt/i2", ports=(9001,), unit="vesma-b.service"))
        _listen(monkeypatch, {9001})
        _holder(monkeypatch, None)
        _units(
            monkeypatch,
            [("vesma.service", "enabled"), ("vesma-b.service", "enabled")],
        )
        result = _run("--all", "--deep")
        assert result.exit_code == 0
        out = _flat(result.output).lower()
        for forbidden in ("bearer", "token", "secret", "password", "topsecret"):
            assert forbidden not in out, forbidden


class TestStatusAllProbeBudget:
    """Fix-9: a diagnostic sweeping many claims degrades HONESTLY when
    the shared probe budget runs out — unprobed evidence is named, the
    silence verdicts it cannot back are suppressed."""

    def test_exhausted_budget_reports_unprobed_endpoints(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.service import instance_registry

        monkeypatch.setattr(instance_registry, "DEFAULT_PROBE_BUDGET", 3)
        for index in range(5):
            claim(
                _claim(
                    instance_id=f"id{index}",
                    home=f"/opt/machine{index}",
                    ports=(9100 + index,),
                )
            )
        _listen(monkeypatch, set())
        _units(monkeypatch, [])
        result = _run("--all")
        assert result.exit_code == 0
        out = _flat(result.output)
        assert "probe budget exhausted, 2 endpoints unprobed" in out
        # the unprobed rows never render a (false) silence verdict
        assert "registry claim without a live endpoint" in out  # the probed ones do

    def test_unprobed_rows_show_unprobed_not_silent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from vesma.service import instance_registry

        monkeypatch.setattr(instance_registry, "DEFAULT_PROBE_BUDGET", 1)
        for index in range(3):
            claim(
                _claim(
                    instance_id=f"idx{index}",
                    home=f"/opt/m{index}",
                    ports=(9200 + index,),
                )
            )
        _listen(monkeypatch, set())
        _units(monkeypatch, [])
        result = _run("--all")
        assert result.exit_code == 0
        out = _flat(result.output)
        assert "unprobed (budget exhausted" in out
        assert "silent (stale claim)" not in out


class TestStatusAllBudgetKeepsProvenVerdicts:
    """Fix round 2 (cascade design finding): a partial probe budget never
    masks a verdict the judge has ALREADY proven — a row whose holder is
    named (own or FOREIGN) renders its verdict with the unprobed remainder
    riding additively, and the foreign row keeps its findings line. The
    mixed evidence shape (live_holder_id + unprobed_ports on ONE row) is
    injected through the probe_claim seam: probe_claim's own spend order
    (the TCP phase completes before the identity phase, and a spent budget
    never revives) cannot produce it natively today — the pins guard the
    RENDERER for any evidence shape, now and after the judge evolves."""

    def _mixed_probe_claim(
        self,
        monkeypatch: pytest.MonkeyPatch,
        target_id: str,
        *,
        holder_id: str,
        listening: tuple[int, ...],
        unprobed: tuple[int, ...],
    ) -> None:
        from vesma.service import instance_registry as reg

        real = reg.probe_claim

        def mixed(claim_row: Any, *, host: str = reg.PROBE_HOST, budget: Any = None) -> Any:
            if claim_row.instance_id == target_id:
                return reg.ClaimProbe(
                    claim=claim_row,
                    live_holder_id=holder_id,
                    listening_ports=listening,
                    unprobed_ports=unprobed,
                )
            return real(claim_row, host=host, budget=budget)

        monkeypatch.setattr(reg, "probe_claim", mixed)

    def test_foreign_verdict_survives_partial_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        claim(_claim(instance_id="aaa111", ports=(9301, 9302)))
        self._mixed_probe_claim(
            monkeypatch,
            "aaa111",
            holder_id="foreign777",
            listening=(9301,),
            unprobed=(9302,),
        )
        _units(monkeypatch, [])
        result = _run("--all")
        assert result.exit_code == 0
        out = _flat(result.output)
        assert "FOREIGN holder (foreign777)" in out  # the verdict, not masked
        assert "; unprobed (budget exhausted: 9302)" in out  # remainder rides additively
        assert "endpoint holds a foreign instance-id" in out  # findings keep the row
        assert "foreign777" in out
        assert "probe budget exhausted, 1 endpoints unprobed: 9302" in out

    def test_native_overlap_tail_does_not_repeat_a_listening_port(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """QA (cascade round 5): ClaimProbe documents that ONE port can be
        in listening_ports AND unprobed_ports (the TCP phase completes,
        the identity phase is budget-starved). The additive unprobed tail
        deduplicates against the verdict's listening ports — a proven
        verdict must not have its port repeated by the tail."""
        claim(_claim(instance_id="bbb222", ports=(9301,)))
        self._mixed_probe_claim(
            monkeypatch,
            "bbb222",
            holder_id="realsrv1",
            listening=(9301,),
            unprobed=(9301,),
        )
        _units(monkeypatch, [])
        result = _run("--all")
        assert result.exit_code == 0
        out = _flat(result.output)
        assert "FOREIGN holder (realsrv1)" in out  # the verdict, not masked
        assert "; unprobed (budget exhausted: 9301)" not in out  # the tail dedups

    def test_own_holder_verdict_survives_partial_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        claim(_claim(instance_id="aaa111", ports=(9301, 9302)))
        self._mixed_probe_claim(
            monkeypatch,
            "aaa111",
            holder_id="aaa111",
            listening=(9301,),
            unprobed=(9302,),
        )
        _units(monkeypatch, [])
        result = _run("--all")
        assert result.exit_code == 0
        out = _flat(result.output)
        assert "live (aaa111); unprobed (budget exhausted: 9302)" in out
        assert "endpoint holds a foreign instance-id" not in out
        assert "registry claim without a live endpoint" not in out
        assert "probe budget exhausted, 1 endpoints unprobed: 9302" in out


class TestDeepSweepStaleBlindSpot:
    """Fix-10: a STALE claim covers nothing (the judge's own verdict) —
    its ports stay in the --deep sweep, so a holder that took over a
    stale claim's port is surfaced, never invisible."""

    def test_stale_claim_ports_are_swept(
        self, no_claim_judge_probes: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        claim(_claim(instance_id="aaa111", ports=(8787,)))

        # the judge marks the claim stale (nothing listens in its world —
        # the silence MUST be faked: the host's own 8787 would otherwise
        # keep the row "occupied, never stale"); the REAL judge is
        # re-armed from the suite-wide stub for the sanitize side effect
        _listen(monkeypatch, set())
        no_claim_judge_probes([8787], scope="user")
        self._pin_deep_env(monkeypatch)
        # NOW something answers on the stale claim's port...
        _listen(monkeypatch, {8787})
        _holder(monkeypatch, "squatter")
        _units(monkeypatch, [])
        result = _run("--all", "--deep")
        assert result.exit_code == 0
        out = _flat(result.output)
        assert "live endpoint outside the registry" in out
        assert "8787" in out and "squatter" in out

    def _pin_deep_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("VESMA_API__PORT", raising=False)
        monkeypatch.setenv("VESMA_API__PORT", "8787")
        monkeypatch.setenv("VESMA_MESH__TCP__PORT", "9102")
        monkeypatch.setenv("VESMA_MCP__FRONT__PORT", "9103")
