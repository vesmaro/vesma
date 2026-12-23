"""Carrier-first agents (HIM wave, card b192f6c9 front 2, 2026-12-24).

Pins the agents twin of the carrier-skills doctrine «частное над общим»:

* the BUNDLE PREDICAT — a carrier owns the flat agents surface only when
  its payload provably ships ``agents/*.md`` (layout fact, not a claim);
* ``deploy``/``setup``/``update`` under such a carrier skip the flat leg,
  sweep the stamped copies (stamped-only) and ride the A1 redirect rows
  keyed ``kind="agents"``; without the bundle proof — and with no carrier
  at all — the flat fallback deploys bit-for-bit as before (the hub
  payload fix rides a separate release train, so the fallback MUST stay);
* the prune verb sweeps the registry-derived flat-AGENTS table ONLY under
  a live agents-bundling carrier (own-only selection unchanged);
* the COLLISION class covers agents rows: stamped flat copies beside a
  live bundle = DUPLICATE (the carrier also shadows them); detect/doctor
  print ``kind=`` so an agents row is never mistaken for a skills row.

Skills-class semantics are deliberately NOT touched (M-slice stable) —
the drift pins here guard that boundary too.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from vesma.cli.integration import (
    AGENTS_CARRIER_FACES,
    AGENTS_CARRIER_TARGETS,
    CARRIER_EXTRA_HOMES_ENV,
    ZCODE_CARRIER_AGENTS_NOTE,
    ZCODE_CARRIER_SKILLS_NOTE,
    IntegrationManager,
    PluginCarrier,
    carrier_bundles_agents,
    flat_agent_surfaces,
    load_targets,
    read_stamp,
    stamp_content,
    surface_collisions,
)
from vesma.cli.main import app

runner = CliRunner()

RELEASE = "9.9.9"  # the manager's own version in the fake-pack tests
STALE = "5.9.9"  # a same-line carrier version, older than RELEASE
FRESH = "9.9.9"  # equal-to-release carrier version (fresh per >=)

VESMA_CURATOR = "vesma-curator.md"
VESMA_PROCESSOR = "vesma-processor.md"


@pytest.fixture(autouse=True)
def _no_operator_env_homes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probes and prune sweeps must never inherit the machine's real
    extra-homes config — writes stay inside the fake tree (same guard as
    the M-slice suite)."""
    monkeypatch.delenv(CARRIER_EXTRA_HOMES_ENV, raising=False)


def _fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "fake-home") -> Path:
    home = tmp_path / name
    (home / ".zcode" / "cli").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


def _install_zcode_carrier(
    home: Path, version: str = FRESH, *, skills: bool = True, agents: bool = False
) -> Path:
    """The zcode cache layout: manifest under ``.zcode-plugin/`` of the
    winning version dir; the ``agents`` flag toggles the payload bundle
    (the hub fix's shape: ``agents/`` beside ``skills/``)."""
    payload = home / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma" / version
    manifest = {"name": "vesma", "version": version}
    if skills:
        manifest["skills"] = "./skills"
    path = payload / ".zcode-plugin" / "plugin.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    if skills:
        skill = payload / "skills" / "vesma-search"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# carrier copy\n", encoding="utf-8")
    if agents:
        agents_dir = payload / "agents"
        agents_dir.mkdir(parents=True)
        (agents_dir / VESMA_CURATOR).write_text("# curator\n", encoding="utf-8")
        (agents_dir / VESMA_PROCESSOR).write_text("# processor\n", encoding="utf-8")
    return payload


def _seed_stamped_agent(home: Path, name: str = VESMA_CURATOR, *, version: str = STALE) -> Path:
    """A stamped flat agent copy the way a previous CLI release minted it."""
    dest = home / ".zcode" / "agents" / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(stamp_content(f"---\nname: {dest.stem}\n---\n# seeded\n", version), "utf-8")
    return dest


def _seed_unstamped(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ── 1. The bundle predicate ───────────────────────────────────────────────────


class TestBundlesPredicate:
    def _carrier(self, payload: Path) -> PluginCarrier:
        return PluginCarrier(root=payload, version=FRESH, payload=payload)

    def test_agents_md_payload_is_a_bundle(self, tmp_path: Path) -> None:
        payload = tmp_path / "vesma" / FRESH
        (payload / "agents").mkdir(parents=True)
        (payload / "agents" / VESMA_CURATOR).write_text("# c\n", encoding="utf-8")
        assert carrier_bundles_agents(self._carrier(payload)) is True

    def test_no_agents_dir_is_not_a_bundle(self, tmp_path: Path) -> None:
        payload = tmp_path / "vesma" / FRESH
        (payload / "skills").mkdir(parents=True)
        assert carrier_bundles_agents(self._carrier(payload)) is False

    def test_empty_agents_dir_is_not_a_bundle(self, tmp_path: Path) -> None:
        payload = tmp_path / "vesma" / FRESH
        (payload / "agents").mkdir(parents=True)
        assert carrier_bundles_agents(self._carrier(payload)) is False

    def test_non_markdown_payload_is_not_a_bundle(self, tmp_path: Path) -> None:
        payload = tmp_path / "vesma" / FRESH
        (payload / "agents" / "notes").mkdir(parents=True)
        assert carrier_bundles_agents(self._carrier(payload)) is False

    def test_missing_tree_fails_soft_not_a_bundle(self, tmp_path: Path) -> None:
        assert carrier_bundles_agents(self._carrier(tmp_path / "nope")) is False

    def test_pinned_payload_dir_wins_over_root(self, tmp_path: Path) -> None:
        """The versioned zcode-cache layout pins ``payload`` to the winning
        version dir — the bundle probe follows it, not the parent."""
        parent = tmp_path / "vesma"
        winner = parent / FRESH
        (winner / "agents").mkdir(parents=True)
        (winner / "agents" / VESMA_CURATOR).write_text("# c\n", encoding="utf-8")
        carrier = PluginCarrier(root=parent, version=FRESH, payload=winner)
        assert carrier_bundles_agents(carrier) is True

    def test_target_and_face_tables_are_the_registry_canon(self) -> None:
        """The rule is table-driven, not hardcoded at call sites: zcode is
        the only target with an agents deploy surface; the zcode harness
        cache is the only owning face."""
        assert frozenset({"zcode"}) == AGENTS_CARRIER_TARGETS
        assert frozenset({"zcode-cache"}) == AGENTS_CARRIER_FACES


# ── 2. Deploy / update / verify ───────────────────────────────────────────────


@pytest.fixture
def agents_pack(tmp_path: Path) -> Path:
    """A minimal pack: one skill + the two pack agents + a zcode target
    with the agents deploy line (the shipped registry shape)."""
    pack = tmp_path / "integrations"
    (pack / "skills").mkdir(parents=True)
    (pack / "agents").mkdir(parents=True)
    (pack / "skills" / "vesma-recall.md").write_text(
        "---\nname: vesma-recall\n---\n# Recall\n", encoding="utf-8"
    )
    (pack / "agents" / VESMA_CURATOR).write_text(
        "---\nname: vesma-curator\ndescription: curator\n---\n# Curator\n"
        "tools: [mcp__vesma__vesma_search]\n",
        encoding="utf-8",
    )
    (pack / "agents" / VESMA_PROCESSOR).write_text(
        "---\nname: vesma-processor\ndescription: processor\n---\n# Processor\n", encoding="utf-8"
    )
    (pack / "targets.yaml").write_text(
        yaml.dump(
            {
                "targets": {
                    "zcode": {
                        "detect": [{"path": "~/.zcode"}],
                        "deploy": {
                            "skills": "~/.zcode/skills/",
                            "agents": "~/.zcode/agents/",
                        },
                        "layout": "nested",
                        "mcp": {"config": "~/.zcode/cli/config.json", "format": "zcode"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return pack


@pytest.fixture
def agents_manager(
    agents_pack: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> IntegrationManager:
    home = tmp_path / "fake-home"
    (home / ".zcode" / "cli").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    cfg = load_targets(agents_pack / "targets.yaml", home=home)
    return IntegrationManager(version=RELEASE, pack_root=agents_pack, targets_config=cfg, home=home)


class TestDeployCarrierAgents:
    def test_bundle_skips_flat_leg_and_sweeps_stamped(
        self, agents_manager: IntegrationManager
    ) -> None:
        """РЕСУРРЕКЦИЯ-ПИН (agents twin): a live carrier that BUNDLES the
        agents surface → setup writes NO flat agents, removes the stamped
        flat copies, never touches foreign/unstamped files; every pack
        agent gets an honest SKIPPED row."""
        home = agents_manager.home
        _install_zcode_carrier(home, agents=True)
        stale = _seed_stamped_agent(home)
        user_agent = _seed_unstamped(home / ".zcode" / "agents" / "gcw-own.md", "user's own\n")

        result = agents_manager.setup("zcode", register_mcp=False)

        assert not (home / ".zcode" / "agents" / VESMA_PROCESSOR).exists(), (
            "the pack's agents are NOT minted flat beside the bundling carrier"
        )
        assert not stale.exists(), "stamped flat copy swept beside the live carrier"
        assert user_agent.exists(), "foreign unstamped file is never touched"
        skips = [r for r in result.files if r.note == ZCODE_CARRIER_AGENTS_NOTE]
        assert len(skips) == 2, "every pack agent gets an honest SKIPPED row"
        assert all(r.status.value == "skipped" for r in skips)
        removed = [
            r
            for r in result.files
            if r.destination == stale and "agents owned by the vesma plugin carrier" in r.note
        ]
        assert len(removed) == 1
        # Skills keep riding their own class (presence-gated, unchanged):
        assert any(r.note == ZCODE_CARRIER_SKILLS_NOTE for r in result.files)

    def test_dry_run_bundle_skips_writes_nothing(self, agents_manager: IntegrationManager) -> None:
        """A dry run reports the same rows and moves nothing."""
        home = agents_manager.home
        _install_zcode_carrier(home, agents=True)
        stale = _seed_stamped_agent(home)
        result = agents_manager.deploy("zcode", dry_run=True)
        assert stale.exists(), "dry-run never removes the stamped copy"
        # VESMA_CURATOR is the seeded path itself; the PACK twin that must
        # never be minted is the second agent.
        assert not (home / ".zcode" / "agents" / VESMA_PROCESSOR).exists(), (
            "dry-run never mints a flat agent beside the bundling carrier"
        )
        assert any(r.note == ZCODE_CARRIER_AGENTS_NOTE for r in result.files)

    def test_carrier_without_bundle_keeps_flat_fallback(
        self, agents_manager: IntegrationManager
    ) -> None:
        """BACKWARD-COMPAT PIN: a live carrier that does NOT bundle agents
        (the pre-fix hub payload — the market state until front 1 lands)
        keeps the flat agents deploy exactly as before: stamped pack
        agents land, no skip rows, the seeded copy is refreshed not swept."""
        home = agents_manager.home
        _install_zcode_carrier(home, agents=False)
        stale = _seed_stamped_agent(home)

        result = agents_manager.setup("zcode", register_mcp=False)

        curator = home / ".zcode" / "agents" / VESMA_CURATOR
        assert curator.is_file()
        assert read_stamp(curator.read_text(encoding="utf-8")) == RELEASE
        assert stale.is_file(), "the seeded copy is refreshed in place, not swept"
        assert not [r for r in result.files if r.note == ZCODE_CARRIER_AGENTS_NOTE]

    def test_no_carrier_deploys_flat_agents(self, agents_manager: IntegrationManager) -> None:
        """Bare machine: the flat agents layer is the ONLY surface — deploy
        it stamped, exactly the legacy mechanics (targets.yaml comment)."""
        home = agents_manager.home
        agents_manager.setup("zcode", register_mcp=False)
        for name in (VESMA_CURATOR, VESMA_PROCESSOR):
            dest = home / ".zcode" / "agents" / name
            assert dest.is_file()
            assert read_stamp(dest.read_text(encoding="utf-8")) == RELEASE

    def test_stale_bundle_emits_agents_redirect_rows(
        self, agents_manager: IntegrationManager
    ) -> None:
        """A bundling carrier OLDER than this release: «не писать дубль ≠
        не обновлять» — the skip holds and the result carries a redirect
        row keyed kind="agents" naming the owning channel."""
        _install_zcode_carrier(agents_manager.home, version=STALE, agents=True)
        result = agents_manager.setup("zcode", register_mcp=False)
        rows = [r for r in result.redirects if r.kind == "agents"]
        assert rows, "the stale bundling carrier redirects the agents surface"
        row = rows[0]
        assert row.face == "zcode-cache"
        assert row.command == "plugin-sync install"
        assert not (agents_manager.home / ".zcode" / "agents" / VESMA_CURATOR).exists()

    def test_update_rides_the_agents_sweep(self, agents_manager: IntegrationManager) -> None:
        home = agents_manager.home
        _install_zcode_carrier(home, agents=True)
        stale = _seed_stamped_agent(home)
        result = agents_manager.update("zcode")
        assert not stale.exists()
        assert any(r.note == ZCODE_CARRIER_AGENTS_NOTE for r in result.files)

    def test_verify_skips_agents_kind_under_bundle(
        self, agents_manager: IntegrationManager
    ) -> None:
        """verify attests only what the CLI owns: no forever-MISSING rows
        for the agents the deploy skip guarantees never exist."""
        _install_zcode_carrier(agents_manager.home, agents=True)
        agents_manager.setup("zcode", register_mcp=False)
        verify = agents_manager.verify("zcode")
        assert not [
            r
            for r in verify.files
            if VESMA_CURATOR in str(r.destination) or VESMA_PROCESSOR in str(r.destination)
        ], "no agents rows at all — the kind is not ours to attest"

    def test_verify_attests_flat_agents_without_bundle(
        self, agents_manager: IntegrationManager
    ) -> None:
        _install_zcode_carrier(agents_manager.home, agents=False)
        agents_manager.setup("zcode", register_mcp=False)
        verify = agents_manager.verify("zcode")
        agent_rows = [r for r in verify.files if VESMA_CURATOR in str(r.destination)]
        assert agent_rows and all(r.status.value == "current" for r in agent_rows)


# ── 3. Prune table + verb ─────────────────────────────────────────────────────


class TestPruneAgentsSurface:
    def test_table_is_registry_derived(self, agents_pack: Path, tmp_path: Path) -> None:
        home = tmp_path / "some-home"
        cfg = load_targets(agents_pack / "targets.yaml", home=home)
        surfaces = flat_agent_surfaces(home, cfg)
        # Only the target that names an agents deploy line contributes a
        # row; targets without one (skills-only, MCP-only) never do.
        assert surfaces == [("zcode", home / ".zcode" / "agents")]

    def test_prune_moves_only_ours_under_bundle(self, agents_manager: IntegrationManager) -> None:
        home = agents_manager.home
        _install_zcode_carrier(home, agents=True)
        stamped = _seed_stamped_agent(home)
        unstamped = _seed_unstamped(
            home / ".zcode" / "agents" / "vesma-handmade.md", "---\nname: vesma-handmade\n---\n"
        )
        foreign = _seed_unstamped(home / ".zcode" / "agents" / "gcw-agent.md", "not ours\n")
        skill = home / ".zcode" / "skills" / "vesma-recall.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text(stamp_content("# s\n", STALE), encoding="utf-8")

        result = agents_manager.prune_flat_skill_surfaces()

        assert not stamped.exists(), "stamped vesma-* agent copy relocated under the bundle"
        assert unstamped.exists(), "unstamped vesma-* name is user property"
        assert foreign.exists(), "foreign names are never ours"
        assert not skill.exists(), "skills-class movers unchanged"
        assert result.moved_total == 2
        assert result.backup_dir is not None
        moved_names = {dest.name for surface in result.surfaces for _, dest in surface.moved}
        assert moved_names == {VESMA_CURATOR, "vesma-recall.md"}
        assert all(dest.is_file() for surface in result.surfaces for _, dest in surface.moved)

    def test_prune_dry_run_moves_nothing(self, agents_manager: IntegrationManager) -> None:
        home = agents_manager.home
        _install_zcode_carrier(home, agents=True)
        stamped = _seed_stamped_agent(home)
        result = agents_manager.prune_flat_skill_surfaces(dry_run=True)
        assert stamped.exists()
        assert result.backup_dir is not None  # a planned path is REPORTED
        assert not result.backup_dir.exists()  # but never created on dry runs

    def test_prune_without_bundle_leaves_agents_surface(
        self, agents_manager: IntegrationManager
    ) -> None:
        """The doctrine asymmetry (pinned): without a bundling carrier the
        flat agent files are the legitimate FALLBACK surface — prune never
        touches them (the skills-class table semantics stay unmoved)."""
        home = agents_manager.home
        _install_zcode_carrier(home, agents=False)  # live carrier, no bundle
        stamped = _seed_stamped_agent(home)
        result = agents_manager.prune_flat_skill_surfaces()
        assert stamped.exists(), "no bundle proof → the agents surface is out of scope"
        assert all(VESMA_CURATOR not in str(src) for s in result.surfaces for src, _ in s.moved)

    def test_prune_idempotent_second_run_moves_nothing(
        self, agents_manager: IntegrationManager
    ) -> None:
        _install_zcode_carrier(agents_manager.home, agents=True)
        _seed_stamped_agent(agents_manager.home)
        first = agents_manager.prune_flat_skill_surfaces()
        assert first.moved_total == 1
        second = agents_manager.prune_flat_skill_surfaces()
        assert second.moved_total == 0
        assert second.backup_dir is None, "a clean sweep leaves no backup shell"


# ── 4. COLLISION class covers agents ──────────────────────────────────────────


def _flat(result: object) -> str:
    return " ".join(str(getattr(result, "output", result)).split())


class TestAgentCollisions:
    def test_stamped_flat_agent_beside_bundle_is_a_collision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True)
        _seed_stamped_agent(home)
        collisions = surface_collisions(home)
        rows = [c for c in collisions if c.kind == "agents"]
        assert rows, "stamped/managed copy beside a live bundle = DUPLICATE"
        c = rows[0]
        assert str(c.surface).endswith(".zcode/agents")
        assert c.face == "zcode-cache"
        assert VESMA_CURATOR in c.names
        assert c.carrier_home == home

    def test_no_bundle_no_agents_row(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=False)
        _seed_stamped_agent(home)
        assert [c for c in surface_collisions(home) if c.kind == "agents"] == []

    def test_no_carrier_generic_is_legitimate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _seed_stamped_agent(home)
        assert surface_collisions(home) == []

    def test_unstamped_overlap_is_not_a_collision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True)
        _seed_unstamped(home / ".zcode" / "agents" / VESMA_CURATOR, "# mine\n")
        assert [c for c in surface_collisions(home) if c.kind == "agents"] == []

    def test_foreign_name_overlap_is_not_a_collision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Own-only discipline (mirrors the skills class): the flat copy's
        NAME must be on both layers; the carrier's ``vesma-curator.md``
        does not implicate an unstamped foreign file."""
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True)
        _seed_unstamped(
            home / ".zcode" / "agents" / "vesma-curator.md", "---\nname: vesma-curator\n---\n"
        )
        assert [c for c in surface_collisions(home) if c.kind == "agents"] == []

    def test_skills_rows_keep_their_kind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Drift guard: the M-slice skills class still reports kind=
        "skills" with its own surface set (the agents twin must not leak
        into the skills table or rename its rows)."""
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, skills=True, agents=False)
        generic = home / ".agents" / "skills" / "vesma-search"
        generic.mkdir(parents=True)
        (generic / "SKILL.md").write_text(stamp_content("# s\n", STALE), encoding="utf-8")
        collisions = [
            c for c in surface_collisions(home) if str(c.surface).endswith(".agents/skills")
        ]
        assert collisions
        assert all(c.kind == "skills" for c in collisions)
        assert all(c.label in {"~/.agents/skills"} for c in collisions)


class TestDoctorAndDetectPrint:
    def test_detect_prints_agents_collision_with_kind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True)
        _seed_stamped_agent(home)
        result = runner.invoke(app, ["integration", "detect", "--home", str(home)])
        assert result.exit_code == 0, result.output
        out = _flat(result)
        assert "collision" in out
        assert "kind=agents" in out, "the row names its artefact class"
        assert "vesma integration prune" in out

    def test_doctor_integration_collision_prescribes_prune(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.cli.doctor import _check_integration

        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True)
        _seed_stamped_agent(home)
        result = _check_integration()
        assert "COLLISION" in result.detail
        assert "[agents]" in result.detail, "the listing distinguishes the class"
        assert "vesma integration prune" in result.detail
        collision_part = result.detail[result.detail.index("COLLISION") :]
        assert "run `vesma integration update`" not in collision_part

    def test_update_bare_target_still_exit3_on_stale_bundle(self, tmp_path: Path) -> None:
        """CLI smoke: the redirect row reaches the live gate — an explicit
        --target run against a stale bundling carrier exits 3 with a
        zcode/agents line (nothing beside the carrier is written)."""
        home = tmp_path / "cli-home"
        (home / ".zcode" / "cli").mkdir(parents=True)
        _install_zcode_carrier(home, version=STALE, agents=True)
        result = runner.invoke(
            app,
            ["integration", "update", "--home", str(home), "--target", "zcode"],
        )
        assert result.exit_code == 3, result.output
        assert "zcode/agents" in _flat(result)
