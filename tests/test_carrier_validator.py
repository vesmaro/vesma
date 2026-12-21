"""Phase 1 (6.23.4) — cross-home carrier probe + three-valued validator.

Pins the A1 redirect-refresh contract (archcom 2026-12-18, binding
amendment A1): «skip» no longer exists — the per-surface verdict is
``deploy_self | skip_fresh | redirect_owner``, where ``redirect_owner``
REPORTS the exact owning-channel command (never auto-executed in
Phase 1; the live setup/update path gates with exit 3) and carrier
detection covers EVERY known home of this machine (primary + distrobox
siblings + configured extras) and the NEW store layouts (VS Code synced
customizations, the Copilot harness store). Probes are read-only
existence checks — the read-only pins below make a write impossible to
miss.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vesma import __version__
from vesma.cli.integration import (
    CARRIER_EXTRA_HOMES_ENV,
    CarrierVerdict,
    IntegrationManager,
    PluginCarrier,
    carrier_surface_verdict,
    discover_carriers,
    find_copilot_store_carrier,
    find_plugin_carrier,
    freshest_sighting,
    known_homes,
    load_targets,
)
from vesma.cli.main import app

runner = CliRunner()

STALE = "5.9.9"  # a same-line (CLI 6.x-era) stale version — never cross-scheme
FRESH = "9999.0.0"  # always newer


def _write_manifest(carrier_dir: Path, version: str | None) -> None:
    carrier_dir.mkdir(parents=True, exist_ok=True)
    payload = {"name": "vesma"}
    if version is not None:
        payload["version"] = version
    (carrier_dir / "plugin.json").write_text(json.dumps(payload), encoding="utf-8")


def _sibling_home(primary: Path, box: str = "vscode-box") -> Path:
    """A distrobox-convention sibling home of the primary home."""
    return primary / ".distrobox" / box / "home"


# ── known_homes ───────────────────────────────────────────────────────────────


class TestKnownHomes:
    def test_primary_plus_distrobox_siblings(self, tmp_path: Path) -> None:
        primary = tmp_path / "host-home"
        primary.mkdir()
        sibling = _sibling_home(primary)
        sibling.mkdir(parents=True)
        homes = known_homes(primary)
        assert homes[0] == primary
        assert sibling in homes

    def test_env_extras_append_and_dedupe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        primary = tmp_path / "host-home"
        primary.mkdir()
        sibling = _sibling_home(primary)
        sibling.mkdir(parents=True)
        extra = tmp_path / "custom-home"
        extra.mkdir()
        monkeypatch.setenv(CARRIER_EXTRA_HOMES_ENV, f"{extra}:{sibling}:{tmp_path / 'ghost'}")
        homes = known_homes(primary)
        assert homes == [primary, sibling, extra]

    def test_missing_entries_dropped_empty_env_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        primary = tmp_path / "host-home"
        primary.mkdir()
        monkeypatch.setenv(CARRIER_EXTRA_HOMES_ENV, f":{tmp_path / 'missing'}::")
        assert known_homes(primary) == [primary]

    def test_probe_is_read_only(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        primary = tmp_path / "host-home"
        (primary / ".distrobox" / "b" / "home").mkdir(parents=True)
        extra = tmp_path / "extra"
        extra.mkdir()
        monkeypatch.setenv(CARRIER_EXTRA_HOMES_ENV, str(extra))
        discover_carriers(primary)

        def snapshot(root: Path) -> set[Path]:
            return {p for p in root.rglob("*")}

        assert snapshot(tmp_path) == {
            primary,
            primary / ".distrobox",
            primary / ".distrobox" / "b",
            primary / ".distrobox" / "b" / "home",
            extra,
        }


# ── store layouts ─────────────────────────────────────────────────────────────


class TestStoreLayouts:
    def test_synced_customization_store_detected(self, tmp_path: Path) -> None:
        carrier = (
            tmp_path
            / ".config"
            / "Code"
            / "agentPlugins"
            / "vscode-synced-customization-agent-host-copilotcli-vesma"
        )
        _write_manifest(carrier, "6.23.3")
        found = find_plugin_carrier(tmp_path)
        assert found is not None
        assert found.root == carrier
        assert found.version == "6.23.3"

    def test_tail_match_requires_the_dash_boundary(self, tmp_path: Path) -> None:
        # «myvesma» merely CONTAINS the name — never a carrier; the
        # dash-tailed form is.
        _write_manifest(tmp_path / ".config" / "Code" / "agentPlugins" / "myvesma", STALE)
        assert find_plugin_carrier(tmp_path) is None
        tail = tmp_path / ".config" / "Code" / "agentPlugins" / "prefix-vesma"
        _write_manifest(tail, STALE)
        assert find_plugin_carrier(tmp_path) is not None

    def test_legacy_agent_plugins_layout_still_detected(self, tmp_path: Path) -> None:
        carrier = tmp_path / ".vscode" / "agent-plugins" / "vesma"
        _write_manifest(carrier, STALE)
        found = find_plugin_carrier(tmp_path)
        assert found is not None and found.root == carrier

    def test_copilot_store_detected_across_marketplace_nesting(self, tmp_path: Path) -> None:
        carrier = tmp_path / ".copilot" / "installed-plugins" / "korrnals" / "vesma"
        _write_manifest(carrier, FRESH)
        found = find_copilot_store_carrier(tmp_path)
        assert found is not None and found.version == FRESH

    def test_unreadable_manifest_still_counts_as_presence(self, tmp_path: Path) -> None:
        carrier = tmp_path / ".copilot" / "installed-plugins" / "korrnals" / "vesma"
        carrier.mkdir(parents=True)
        (carrier / "plugin.json").write_text("{broken", encoding="utf-8")
        found = find_copilot_store_carrier(tmp_path)
        assert found is not None and found.version is None

    # ── R13 match narrowing: copilot-store = exact name OR payload sign ──

    def _write_store_manifest(self, carrier_dir: Path, manifest: dict) -> Path:
        carrier_dir.mkdir(parents=True, exist_ok=True)
        path = carrier_dir / "plugin.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return path

    def test_copilot_store_tail_name_without_skills_dir_is_not_a_carrier(
        self, tmp_path: Path
    ) -> None:
        """The gcw-vesma class (live R12 defect): a THIRD-PARTY plugin whose
        name legitimately ends in ``-vesma`` and whose manifest declares
        skills — but ships NO ``skills/`` directory — is not our carrier."""
        carrier = tmp_path / ".copilot" / "installed-plugins" / "_local" / "gcw-vesma"
        self._write_store_manifest(
            carrier,
            {
                "name": "gcw-vesma",
                "version": "0.6.0",
                "skills": ["compaction-resilience", "context-compression"],
            },
        )
        assert find_copilot_store_carrier(tmp_path) is None

    def test_copilot_store_tail_name_with_present_skills_dir_is_a_carrier(
        self, tmp_path: Path
    ) -> None:
        """A tail-matched directory that carries the payload sign (manifest
        declares skills AND ``skills/`` exists) still counts — the store
        layouts that namespace OUR plugin under a long tail keep working."""
        carrier = tmp_path / ".copilot" / "installed-plugins" / "korrnals" / "hub-vesma"
        self._write_store_manifest(
            carrier, {"name": "vesma", "version": FRESH, "skills": "./skills"}
        )
        (carrier / "skills" / "vesma-recall").mkdir(parents=True)
        (carrier / "skills" / "vesma-recall" / "SKILL.md").write_text("# p\n", encoding="utf-8")
        found = find_copilot_store_carrier(tmp_path)
        assert found is not None and found.version == FRESH and found.root == carrier

    def test_copilot_store_exact_name_counts_even_without_payload(self, tmp_path: Path) -> None:
        """The exact name keeps the bare presence contract (hollow verdicts
        belong to the heal plan's payload predicate, not the detector)."""
        carrier = tmp_path / ".copilot" / "installed-plugins" / "korrnals" / "vesma"
        self._write_store_manifest(carrier, {"name": "vesma", "version": STALE})
        found = find_copilot_store_carrier(tmp_path)
        assert found is not None and found.version == STALE

    def test_vscode_face_tail_match_is_not_narrowed(self, tmp_path: Path) -> None:
        """The narrowing is the copilot-store face ONLY: the vscode synced
        customizations store namespaces OUR plugin into a long tail-matched
        name, so its tail-match stays load-bearing even without payload."""
        carrier = (
            tmp_path
            / ".config"
            / "Code"
            / "agentPlugins"
            / "vscode-synced-customization-agent-host-copilotcli-vesma"
        )
        self._write_store_manifest(carrier, {"name": "vesma", "version": FRESH})
        found = find_plugin_carrier(tmp_path)
        assert found is not None and found.root == carrier


# ── cross-home discovery ──────────────────────────────────────────────────────


class TestDiscovery:
    def test_sibling_home_carrier_detected_with_face(self, tmp_path: Path) -> None:
        primary = tmp_path / "host-home"
        primary.mkdir()
        carrier = (
            _sibling_home(primary)
            / ".zcode"
            / "cli"
            / "plugins"
            / "cache"
            / "agent-plugins"
            / "vesma"
            / STALE
            / ".zcode-plugin"
        )
        _write_manifest(carrier, STALE)
        sightings = discover_carriers(primary)
        assert len(sightings) == 1
        assert sightings[0].face == "zcode-cache"
        assert sightings[0].home == _sibling_home(primary)
        assert sightings[0].carrier.version == STALE

    def test_freshest_wins_and_none_version_sorts_low(self, tmp_path: Path) -> None:
        best = PluginCarrier(root=tmp_path / "a", version="9.9.9")
        unreadable = PluginCarrier(root=tmp_path / "b", version=None)
        low = PluginCarrier(root=tmp_path / "c", version="0.1.0")
        from vesma.cli.integration import CarrierSighting

        sightings = [
            CarrierSighting(face="vscode", home=tmp_path, carrier=low),
            CarrierSighting(face="zcode-cache", home=tmp_path, carrier=unreadable),
            CarrierSighting(face="copilot-store", home=tmp_path, carrier=best),
        ]
        assert freshest_sighting(sightings) is sightings[2]
        # A readable version outranks an unreadable one (more informative
        # redirect report); both verdicts are redirect_owner anyway.
        assert freshest_sighting(sightings[:2]) is sightings[0]
        assert freshest_sighting([]) is None

    def test_env_extra_home_carrier_detected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        primary = tmp_path / "host-home"
        primary.mkdir()
        extra = tmp_path / "custom-home"
        carrier = extra / ".vscode" / "agent-plugins" / "vesma"
        _write_manifest(carrier, STALE)
        monkeypatch.setenv(CARRIER_EXTRA_HOMES_ENV, str(extra))
        faces = [s.face for s in discover_carriers(primary)]
        assert "vscode" in faces


# ── the three-valued validator ────────────────────────────────────────────────


class TestCarrierSurfaceVerdict:
    def test_no_carrier_deploys_self(self) -> None:
        assert carrier_surface_verdict(None, __version__) is CarrierVerdict.DEPLOY_SELF

    def test_fresh_carrier_skips(self) -> None:
        carrier = PluginCarrier(root=Path("/c"), version=FRESH)
        assert carrier_surface_verdict(carrier, __version__) is CarrierVerdict.SKIP_FRESH

    def test_stale_carrier_redirects(self) -> None:
        carrier = PluginCarrier(root=Path("/c"), version=STALE)
        assert carrier_surface_verdict(carrier, __version__) is CarrierVerdict.REDIRECT_OWNER

    def test_unreadable_freshness_fails_closed_to_redirect(self) -> None:
        carrier = PluginCarrier(root=Path("/c"), version=None)
        assert carrier_surface_verdict(carrier, __version__) is CarrierVerdict.REDIRECT_OWNER

    def test_cross_scheme_version_line_never_claims_stale(self) -> None:
        """A hub-marketplace product line (0.x) is NOT comparable with 6.x.

        Verified live 2026-12-18: the Copilot-harness-store carrier
        carries its OWN product version (0.6.0) — a dotted compare across
        the schemes would manufacture a false «stale» forever. The
        verdict fail-closes to redirect_owner (never write beside an
        unproven carrier) while the freshness state stays «unknown» —
        the report must never claim «older than the release».
        """
        from vesma.cli.integration import freshness_against

        carrier = PluginCarrier(root=Path("/c"), version="0.6.0")
        assert freshness_against("0.6.0", __version__) == "unknown"
        assert carrier_surface_verdict(carrier, __version__) is CarrierVerdict.REDIRECT_OWNER


# ── the deploy leg under a cross-home carrier ─────────────────────────────────


class TestDeployLeg:
    @pytest.fixture
    def host_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[IntegrationManager, Path]:
        """Manager over the real shipped pack serving a fake primary home.

        The manager home IS the process home (second-home guard): the
        autouse fixture flips HOME next to tmp_path, so this fixture pins
        HOME to the fake primary explicitly.
        """
        home = tmp_path / "host-home"
        home.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(Path, "home", lambda: home)
        cfg = load_targets(home=home)
        return IntegrationManager(version=__version__, targets_config=cfg, home=home), home

    def _sibling_zcode_carrier(self, home: Path, version: str) -> Path:
        carrier = (
            _sibling_home(home)
            / ".zcode"
            / "cli"
            / "plugins"
            / "cache"
            / "agent-plugins"
            / "vesma"
            / version
            / ".zcode-plugin"
        )
        _write_manifest(carrier, version)
        return carrier

    def test_stale_sibling_carrier_redirects_skills(
        self, host_env: tuple[IntegrationManager, Path]
    ) -> None:
        mgr, home = host_env
        self._sibling_zcode_carrier(home, STALE)
        result = mgr.deploy("zcode")
        assert result.redirects, "stale carrier must produce a redirect row"
        row = result.redirects[0]
        assert row.target == "zcode"
        assert row.kind == "skills"
        assert row.face == "zcode-cache"
        assert row.command == "plugin-sync install"
        assert row.carrier_version == STALE
        assert _sibling_home(home) in row.carrier_home.parents
        # Nothing flat was minted beside the carrier — the skip still holds.
        assert not (home / ".zcode" / "skills").exists()

    def test_fresh_sibling_carrier_skips_without_redirect(
        self, host_env: tuple[IntegrationManager, Path]
    ) -> None:
        mgr, home = host_env
        self._sibling_zcode_carrier(home, FRESH)
        result = mgr.deploy("zcode")
        assert not result.redirects
        assert not (home / ".zcode" / "skills").exists()

    def test_mixed_fleet_stale_owning_face_redirects(
        self, host_env: tuple[IntegrationManager, Path]
    ) -> None:
        """A fresh sibling face must not hide a stale owning face (F2).

        The zcode surface is owned by the zcode-cache face ONLY: with a
        stale zcode-cache carrier AND a fresh vscode-face carrier in the
        sibling home, the machine-wide freshest read fresh (the
        false-clean this pin kills — skip_fresh with NO redirect row);
        the per-owning-face verdict redirects and the row names the
        zcode-cache face.
        """
        mgr, home = host_env
        self._sibling_zcode_carrier(home, STALE)
        vscode = _sibling_home(home) / ".vscode" / "agent-plugins" / "vesma"
        _write_manifest(vscode, FRESH)
        result = mgr.deploy("zcode")
        assert result.redirects, "stale owning face must redirect despite a fresh sibling"
        assert [row.face for row in result.redirects] == ["zcode-cache"]
        assert result.redirects[0].command == "plugin-sync install"

    def test_no_carrier_deploys_flat(self, host_env: tuple[IntegrationManager, Path]) -> None:
        mgr, home = host_env
        result = mgr.deploy("zcode")
        assert not result.redirects
        assert (home / ".zcode" / "skills").is_dir()

    def test_setup_mcp_redirect_under_stale_carrier(
        self, host_env: tuple[IntegrationManager, Path]
    ) -> None:
        mgr, home = host_env
        self._sibling_zcode_carrier(home, STALE)
        result = mgr.setup("zcode", register_mcp=True)
        kinds = {row.kind for row in result.redirects}
        assert "mcp" in kinds
        assert result.mcp_note == (
            "MCP handled by the zcode plugin carrier (agent-plugins/vesma) "
            "— harness config not duplicated"
        )
        # The harness config was never minted beside the carrier.
        assert not (home / ".zcode" / "cli" / "config.json").exists()


# ── the live gate: report + exit 3 ────────────────────────────────────────────


class TestLiveGate:
    @staticmethod
    def _flat(result: object) -> str:
        """Console output with line wraps normalized to single spaces.

        The report header is longer than one rich line at the CliRunner
        width — substring asserts must be wrap-immune.
        """
        return " ".join(str(getattr(result, "output", result)).split())

    def _prepare(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str) -> Path:
        """Fake primary home with a detected zcode target + sibling carrier."""
        home = tmp_path / "host-home"
        (home / ".zcode").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(Path, "home", lambda: home)
        carrier = (
            _sibling_home(home)
            / ".zcode"
            / "cli"
            / "plugins"
            / "cache"
            / "agent-plugins"
            / "vesma"
            / version
            / ".zcode-plugin"
        )
        _write_manifest(carrier, version)
        return home

    def test_update_exits_3_with_owning_command(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = self._prepare(tmp_path, monkeypatch, STALE)
        result = runner.invoke(
            app, ["integration", "update", "--target", "zcode", "--home", str(home)]
        )
        assert result.exit_code == 3, result.output
        output = self._flat(result)
        assert "A1 redirect" in output
        assert "plugin-sync install" in output

    def test_update_fresh_carrier_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = self._prepare(tmp_path, monkeypatch, FRESH)
        result = runner.invoke(
            app, ["integration", "update", "--target", "zcode", "--home", str(home)]
        )
        assert result.exit_code == 0, result.output
        assert "A1 redirect" not in result.output

    def test_setup_exits_3_and_reports(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = self._prepare(tmp_path, monkeypatch, STALE)
        result = runner.invoke(
            app,
            [
                "integration",
                "setup",
                "--target",
                "zcode",
                "--home",
                str(home),
                "--no-wire-agents",
                "--no-mcp",
            ],
        )
        assert result.exit_code == 3, result.output
        output = self._flat(result)
        # Neutral header (review F1) + the proven-stale row suffix.
        assert "carrier-owned surface(s) need a refresh through their owning channel" in output
        assert "older than this release" in output
        assert "plugin-sync install" in output
        assert "auto-execution is a Phase 2 decision" in output

    def test_report_marks_unknown_freshness(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unknown-freshness row must NEVER read «older than this release».

        Review F1 pin — the hole the P1 passed through: only the stale
        branch was pinned, so the report header claimed «older than this
        release» for a cross-scheme carrier (the hub marketplace 0.x
        product line, verified live). The verdict still redirects
        (fail-closed), but the row says «freshness unknown».
        """
        home = tmp_path / "host-home"
        (home / ".agents").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(Path, "home", lambda: home)
        carrier = _sibling_home(home) / ".copilot" / "installed-plugins" / "korrnals" / "vesma"
        _write_manifest(carrier, "0.6.0")  # cross-scheme product line
        result = runner.invoke(
            app, ["integration", "update", "--target", "agents", "--home", str(home)]
        )
        assert result.exit_code == 3, result.output
        output = self._flat(result)
        assert "freshness unknown" in output
        assert "older than this release" not in output
