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
    # Settings()-derived config sources must not leak the operator's real
    # config file into the --deep sweep (defaults + explicit env only).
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
