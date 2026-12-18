"""Phase 2 healer — plan / apply / verify / rollback / TTL pins.

Archcom 2026-12-18 contract v1.1 §4 Phase 2 + amendments A2/A4 (slice
VESMA-R3): the acceptance gate is «100% mv / 0 rm / 0 edits of foreign
content / a re-heal finds nothing / smoke green or auto-rollback». The
pins below hold the healer to exactly that: selection needs the DOUBLE
ownership proof (``vesma-`` prefix + current stamp) AND the duplicate
predicate (a live carrier of an OWNING face — presence, not freshness);
``mcp.json`` and any config surface are refused even when the matrix
lies; every move is an atomic ``os.rename`` journaled before the next
one runs; a red verifier leg (stamp inventory, MCP smoke probe, carrier
presence with a real skills payload) rolls the batch back in reverse
order; the A4 TTL purge (14 days, age FROM THE NAME, ownership proof)
runs only inside ``--apply`` and only over our namespaced backup
directories.

Hermeticity: every test runs under a fake ``HOME`` (tmp), the extra-homes
env is cleared so the cross-home probe cannot leave the fixture, and the
MCP probe is ALWAYS the injectable seam (a real server is never spawned).
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vesma.cli.healer import (
    HEALER_BACKUP_TTL_DAYS,
    Healer,
    McpProbeResult,
)
from vesma.cli.integration import (
    CARRIER_EXTRA_HOMES_ENV,
    discover_carriers,
    stamp_content,
)
from vesma.cli.main import app

runner = CliRunner()

VERSION = "9.9.9"
STALE = "6.23.1"  # same-line (CLI 6.x-era) stale carrier version


def _ok_probe() -> McpProbeResult:
    return McpProbeResult(True, 3, "initialize ok, tools/list = 3 tool(s)")


def _failing_probe() -> McpProbeResult:
    return McpProbeResult(False, 0, "mcp-server exited rc=1")


def _surface(path: str, *, owner_face: str = "user") -> dict:
    """A matrix skills surface in the vendored v2 shape (artifact, writable)."""
    return {
        "kind": "skills",
        "path": path,
        "scope": "user",
        "state_class": "artifact_surface",
        "mutability": "writable",
        "ownership": {"managed_by": "user"},
        "discovery": [{"reader_face": "vscode-copilot", "owner_face": owner_face}],
    }


def _matrix(surfaces: dict[str, list[dict]]) -> dict:
    """Object-form harnesses: each harness value is {"surfaces": [...]}."""
    return {
        "schema_version": 2,
        "revision": "2026-12-18",
        "harnesses": {name: {"surfaces": items} for name, items in surfaces.items()},
    }


@pytest.fixture
def heal_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A fake served home + a vendored matrix with the two healable surfaces."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(CARRIER_EXTRA_HOMES_ENV, raising=False)
    pack = tmp_path / "integrations"
    pack.mkdir()
    (pack / "him.json").write_text(
        json.dumps(
            _matrix(
                {
                    "vscode-copilot": [
                        _surface("~/.agents/skills/"),
                        _surface("~/.copilot/skills/"),
                    ],
                    "codex-agents": [_surface("~/.agents/skills/")],
                }
            )
        ),
        encoding="utf-8",
    )
    return home, pack


def _healer(home: Path, pack: Path, *, probe=_ok_probe) -> Healer:
    return Healer(home, version=VERSION, matrix_root=pack, mcp_probe=probe)


def _install_vscode_carrier(home: Path, *, version: str = STALE, with_payload: bool = True) -> Path:
    """The hub carrier in the published depth-5 agent-plugins layout."""
    carrier = (
        home
        / ".vscode"
        / "agent-plugins"
        / "github.com"
        / "Korrnals"
        / "vscode-plugins"
        / "plugins"
        / "vesma"
    )
    carrier.mkdir(parents=True)
    (carrier / "plugin.json").write_text(
        json.dumps({"name": "vesma", "version": version}), encoding="utf-8"
    )
    if with_payload:
        skill = carrier / "skills" / "vesma-recall" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("# carrier payload skill\n", encoding="utf-8")
    return carrier


def _seed_stamped(home: Path, rel: str, *, version: str = STALE) -> Path:
    """A stamped flat skill copy the pre-healer deploy story minted."""
    dest = home / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(stamp_content("# stale flat copy\n", version), encoding="utf-8")
    return dest


def _seed_flat_skill(home: Path, rel: str, body: str) -> Path:
    dest = home / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(body, encoding="utf-8")
    return dest


class TestSelection:
    """Selection: prefix + stamp + duplicate predicate + bounded table."""

    def test_stamped_duplicates_planned_under_carrier(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        _install_vscode_carrier(home)
        a = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        c = _seed_stamped(home, ".copilot/skills/vesma-search/SKILL.md")

        plan = _healer(home, pack).plan()

        by_surface = {surface.declared: surface for surface in plan.surfaces}
        assert by_surface["~/.agents/skills"].carrier_present
        assert by_surface["~/.copilot/skills"].carrier_present
        agents_entries = by_surface["~/.agents/skills"].entries
        assert [entry.source for entry in agents_entries] == [a.parent]
        assert [entry.dest_name for entry in agents_entries] == ["vesma-recall"]
        assert by_surface["~/.copilot/skills"].entries[0].source == c.parent
        assert plan.refusals == () and plan.out_of_scope == ()

    def test_dual_harness_declaration_heals_once(self, heal_env: tuple[Path, Path]) -> None:
        """~/.agents/skills is declared by TWO harnesses — one plan row, one move."""
        home, pack = heal_env
        _install_vscode_carrier(home)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        outcome = _healer(home, pack).apply(_healer(home, pack).plan())

        assert len(outcome.moved) == 1, "one physical move despite two matrix declarations"
        src, _dest = outcome.moved[0]
        assert "agents/skills/vesma-recall" in src.as_posix()

    def test_foreign_and_unstamped_entries_are_skipped_names(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        home, pack = heal_env
        _install_vscode_carrier(home)
        keeper = _seed_flat_skill(home, ".agents/skills/keeper/note.md", "user's own\n")
        unstamped = _seed_flat_skill(home, ".agents/skills/vesma-shadow/SKILL.md", "# no stamp\n")

        plan = _healer(home, pack).plan()

        agents = {s.declared: s for s in plan.surfaces}["~/.agents/skills"]
        assert agents.entries == ()
        assert set(agents.skipped) == {"keeper", "vesma-shadow"}
        assert keeper.exists() and unstamped.exists()

    def test_no_carrier_nothing_is_healable(self, heal_env: tuple[Path, Path]) -> None:
        """CLI-only machine: no owning carrier → the flat layer IS the owner."""
        home, pack = heal_env
        assert discover_carriers(home) == []
        stamped = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        plan = _healer(home, pack).plan()

        agents = {s.declared: s for s in plan.surfaces}["~/.agents/skills"]
        assert not agents.carrier_present
        assert agents.entries == ()
        assert stamped.exists(), "entries are never touched without an owning carrier"

    def test_both_faces_present_agents_surface_still_heals(
        self, heal_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P3-review unpinned (a): vscode AND zcode-cache carriers in ONE home —
        the agents compat surface stays healable, honest rows for both faces."""
        home, pack = heal_env
        _install_vscode_carrier(home)
        zcache = home / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma"
        (zcache / ".zcode-plugin").mkdir(parents=True)
        (zcache / ".zcode-plugin" / "plugin.json").write_text(
            json.dumps({"name": "vesma", "version": STALE}), encoding="utf-8"
        )
        assert {s.face for s in discover_carriers(home)} == {"vscode", "zcode-cache"}
        stamped = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        plan = _healer(home, pack).plan()

        agents = {s.declared: s for s in plan.surfaces}["~/.agents/skills"]
        assert agents.carrier_present
        assert [entry.source for entry in agents.entries] == [stamped.parent]

    def test_out_of_scope_surface_is_named_never_touched(self, heal_env: tuple[Path, Path]) -> None:
        """Matrix-marked artifact_surface OUTSIDE the bounded table: stamped
        entries become warning rows, never moves (the honest Phase 2 edge)."""
        home, pack = heal_env
        _install_vscode_carrier(home)
        (pack / "him.json").write_text(
            json.dumps(
                _matrix(
                    {
                        "vscode-copilot": [
                            _surface("~/.agents/skills/"),
                            _surface("~/.claude/skills/"),
                        ]
                    }
                )
            ),
            encoding="utf-8",
        )
        orphan = _seed_stamped(home, ".claude/skills/vesma-ghost/SKILL.md")

        plan = _healer(home, pack).plan()

        assert plan.out_of_scope and "vesma-ghost" in plan.out_of_scope[0]
        assert orphan.exists()

    def test_matrix_refusal_is_fail_closed(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        (pack / "him.json").write_text("{broken", encoding="utf-8")
        from vesma.him import reader as him_reader

        with pytest.raises(him_reader.HIMError):
            _healer(home, pack).plan()


class TestMcpGuard:
    """Contract §5 defence in depth: the matrix cannot make mcp/config healable."""

    def test_matrix_lying_mcp_surface_is_a_refusal(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        (pack / "him.json").write_text(
            json.dumps(
                _matrix(
                    {
                        "vscode-copilot": [
                            _surface("~/.agents/mcp.json"),
                            _surface("~/.agents/skills/"),
                        ]
                    }
                )
            ),
            encoding="utf-8",
        )
        _install_vscode_carrier(home)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        plan = _healer(home, pack).plan()

        assert len(plan.refusals) == 1
        assert "forbidden" in plan.refusals[0]
        agents = {s.declared: s for s in plan.surfaces}["~/.agents/skills"]
        assert agents.entries, "the honest surface in the same matrix still plans"

    def test_json_config_surface_is_a_refusal_too(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        (pack / "him.json").write_text(
            json.dumps(_matrix({"vscode-copilot": [_surface("~/.copilot/config.toml")]})),
            encoding="utf-8",
        )
        plan = _healer(home, pack).plan()
        assert len(plan.refusals) == 1
        assert "config" in plan.refusals[0]


class TestApplyMoveJournalManifest:
    """100% mv / 0 rm: every move lands in the backup with journal + manifest."""

    def test_apply_moves_journals_and_manifests(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        _install_vscode_carrier(home)
        a = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        content_a = a.read_text(encoding="utf-8")

        plan = _healer(home, pack).plan()
        outcome = _healer(home, pack).apply(plan)

        assert not outcome.rolled_back and outcome.defect is None
        assert len(outcome.moved) == 1
        src, dest = outcome.moved[0]
        assert src == a.parent and not src.exists(), "MOVE: the source is gone"
        assert dest.parent.name.startswith("skills-prune-")
        assert dest.parent.parent == home / ".local" / "share" / "vesma" / "backups"
        assert (dest / "SKILL.md").read_text(encoding="utf-8") == content_a
        # Journal: one complete move line.
        journal = home / ".local" / "share" / "vesma" / "backups" / "heal-journal.jsonl"
        lines = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        moves = [line for line in lines if line["action"] == "move"]
        assert len(moves) == 1
        assert moves[0]["source"] == str(a.parent)
        assert moves[0]["dest"] == str(dest)
        assert moves[0]["checksum"], "the tree checksum rides the journal line"
        assert moves[0]["version"] == VERSION
        # Manifest inside the backup dir.
        manifest = dest.parent / "heal-run.manifest.json"
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        assert payload["version"] == VERSION
        assert payload["run_id"]
        assert len(payload["moved"]) == 1
        assert payload["moved"][0]["checksum"] == moves[0]["checksum"]
        assert outcome.journal_path == journal
        assert outcome.manifest_path == manifest

    def test_reheal_finds_nothing(self, heal_env: tuple[Path, Path]) -> None:
        """The Phase 2 gate: a repeated heal after a successful one is a no-op."""
        home, pack = heal_env
        _install_vscode_carrier(home)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        healer = _healer(home, pack)
        first = healer.apply(healer.plan())
        assert len(first.moved) == 1

        second_plan = healer.plan()
        assert all(not surface.entries for surface in second_plan.surfaces), (
            "a re-heal plans nothing — the duplicates are gone"
        )

        second = healer.apply(second_plan)

        assert second.moved == []
        assert second.defect is None
        assert second.rolled_back is False


class TestToctou:
    """CWE-367 discipline: the stamp is re-read at move time, honest skips."""

    def test_entry_vanished_between_plan_and_apply(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        _install_vscode_carrier(home)
        a = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        healer = _healer(home, pack)
        plan = healer.plan()
        assert len(plan.surfaces[0].entries) == 1
        import shutil

        shutil.rmtree(a.parent)  # the entry vanishes after the plan

        outcome = healer.apply(plan)

        assert outcome.moved == []
        assert outcome.rolled_back is False
        assert outcome.defect is None
        assert len(outcome.skipped_rows) == 1
        assert "vanished between plan and apply" in outcome.skipped_rows[0]

    def test_re_stamp_failed_between_plan_and_apply(self, heal_env: tuple[Path, Path]) -> None:
        """The entry survived but lost its stamp — no longer provably ours."""
        home, pack = heal_env
        _install_vscode_carrier(home)
        a = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        healer = _healer(home, pack)
        plan = healer.plan()
        a.write_text("# stamp stripped by a concurrent writer\n", encoding="utf-8")

        outcome = healer.apply(plan)

        assert outcome.moved == []
        assert outcome.defect is None
        assert "no longer provably ours" in outcome.skipped_rows[0]
        assert a.exists()


class TestExdev:
    """A rename that cannot happen (cross-device) is an honest skip, not a crash."""

    def test_rename_oserror_is_an_honest_skip(
        self, heal_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import errno

        home, pack = heal_env
        _install_vscode_carrier(home)
        a = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        healer = _healer(home, pack)
        plan = healer.plan()

        def exdev_rename(src: object, dst: object) -> None:
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        monkeypatch.setattr("vesma.cli.healer.os.rename", exdev_rename)

        outcome = healer.apply(plan)

        assert outcome.moved == []
        assert outcome.defect is None
        assert a.exists(), "the entry stays in place when rename cannot run"
        assert "rename failed" in outcome.skipped_rows[0]
        assert "honest skip" in outcome.skipped_rows[0]


class TestRollback:
    """Any red verifier leg → reverse-order restore, journaled, LOUD defect."""

    def test_red_mcp_probe_rolls_back_byte_identical(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        _install_vscode_carrier(home)
        a = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        b = _seed_stamped(home, ".copilot/skills/vesma-search/SKILL.md")
        content_a = a.read_text(encoding="utf-8")
        content_b = b.read_text(encoding="utf-8")
        healer = _healer(home, pack, probe=_failing_probe)
        plan = healer.plan()

        outcome = healer.apply(plan)

        assert outcome.rolled_back is True
        assert outcome.defect is not None and "2-mcp-probe" in outcome.defect
        assert outcome.un_restored == []
        assert a.exists() and b.exists(), "the batch is back in place"
        assert a.read_text(encoding="utf-8") == content_a
        assert b.read_text(encoding="utf-8") == content_b
        journal = home / ".local" / "share" / "vesma" / "backups" / "heal-journal.jsonl"
        lines = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        actions = [line["action"] for line in lines]
        assert actions.count("move") == 2
        assert actions.count("rollback") == 2, "every move got its rollback line"

    def test_carrier_without_skills_payload_rolls_back(self, heal_env: tuple[Path, Path]) -> None:
        """Verifier leg 3: we healed under a FALSE owner — RED and restore.

        A carrier manifest without a ``skills/`` payload does not carry the
        layer the flat copies duplicate; treating it as the owner would
        strand the skills. The batch restores.
        """
        home, pack = heal_env
        _install_vscode_carrier(home, with_payload=False)
        a = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        content_a = a.read_text(encoding="utf-8")
        healer = _healer(home, pack)
        plan = healer.plan()

        outcome = healer.apply(plan)

        assert outcome.rolled_back is True
        assert outcome.defect is not None and "3-carrier-presence" in outcome.defect
        assert a.exists() and a.read_text(encoding="utf-8") == content_a

    def test_unrestorable_pair_is_a_critical_defect(
        self, heal_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rollback itself failing is LOUD: un_restored names the recovery."""
        home, pack = heal_env
        _install_vscode_carrier(home)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        healer = _healer(home, pack, probe=_failing_probe)
        plan = healer.plan()
        moves: list[tuple[object, object]] = []
        original = os.rename

        def flaky_rename(src: object, dst: object) -> None:
            if moves:
                raise OSError(18, "rollback rename refused")
            moves.append((src, dst))
            original(str(src), str(dst))  # type: ignore[arg-type]

        monkeypatch.setattr("vesma.cli.healer.os.rename", flaky_rename)

        outcome = healer.apply(plan)

        assert outcome.rolled_back is True
        assert len(outcome.un_restored) == 1, "the failed restore is named, not hidden"
        src, dest = outcome.un_restored[0]
        assert dest.exists() and not src.exists()


class TestTtl:
    """A4: 14-day TTL over OUR namespaced backup dirs, apply-only, proof-gated."""

    def _backup_dir(self, home: Path, name: str, *, stamped: bool) -> Path:
        backup = home / ".local" / "share" / "vesma" / "backups" / name
        backup.mkdir(parents=True)
        if stamped:
            skill = backup / "vesma-recall" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(stamp_content("# pruned duplicate\n", "6.23.0"), encoding="utf-8")
        return backup

    def test_expired_proven_backup_is_purged_apply_only(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        _install_vscode_carrier(home)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        backups = home / ".local" / "share" / "vesma" / "backups"
        old_name = "skills-prune-" + (
            datetime.now(UTC) - timedelta(days=HEALER_BACKUP_TTL_DAYS + 2)
        ).strftime("%Y%m%dT%H%M%SZ")
        # +1 day in the future: never TTL-eligible AND never colliding with
        # the timestamped backup dir this very apply run creates.
        fresh_name = "skills-prune-" + (datetime.now(UTC) + timedelta(days=1)).strftime(
            "%Y%m%dT%H%M%SZ"
        )
        old = self._backup_dir(home, old_name, stamped=True)
        fresh = self._backup_dir(home, fresh_name, stamped=True)
        foreign_named = backups / "my-own-backups"
        foreign_named.mkdir()
        (foreign_named / "data.txt").write_text("not ours\n", encoding="utf-8")
        healer = _healer(home, pack)

        plan = healer.plan()
        assert [str(p.path) for p in plan.purges] == [str(old)]
        assert plan.purges[0].proof == "stamped vesma-* content"
        assert foreign_named.exists(), "dry-run/plan deletes nothing"

        outcome = healer.apply(plan)

        assert not old.exists(), "expired + proven = purged"
        assert fresh.exists(), "fresh backup stays"
        assert foreign_named.exists()
        assert any("my-own-backups" in row for row in plan.kept_foreign), (
            "a foreign-named entry in the backups root is kept AND named"
        )
        assert [str(p) for p in outcome.purged] == [str(old)]
        journal = backups / "heal-journal.jsonl"
        lines = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        purges = [line for line in lines if line["action"] == "ttl-purge"]
        assert len(purges) == 1 and purges[0]["source"] == str(old)

    def test_expired_foreign_content_backup_is_kept_and_warned(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        home, pack = heal_env
        old_name = "skills-prune-" + (
            datetime.now(UTC) - timedelta(days=HEALER_BACKUP_TTL_DAYS + 2)
        ).strftime("%Y%m%dT%H%M%SZ")
        suspect = self._backup_dir(home, old_name, stamped=False)
        (suspect / "somebody-elses.txt").write_text("not provably ours\n", encoding="utf-8")

        plan = _healer(home, pack).plan()

        assert plan.purges == ()
        assert any("ownership" in row and "KEPT" in row for row in plan.kept_foreign)
        assert suspect.exists(), "no proof — no purge, ever"

    def test_ttl_never_touches_live_surfaces(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        carrier = _install_vscode_carrier(home)  # the LIVE skills payload
        live_payload = carrier / "skills" / "vesma-recall" / "SKILL.md"
        duplicate = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        old_name = "agents-prune-" + (
            datetime.now(UTC) - timedelta(days=HEALER_BACKUP_TTL_DAYS + 30)
        ).strftime("%Y%m%dT%H%M%SZ")
        old = self._backup_dir(home, old_name, stamped=True)

        outcome = _healer(home, pack).apply(_healer(home, pack).plan())

        assert outcome.purged == [old]
        assert live_payload.exists(), "the carrier payload is never touched by TTL or heal"
        assert not duplicate.parent.exists(), "the flat duplicate still heals beside the purge"
        assert outcome.purged[0] == old


def _patch_vendored_matrix(monkeypatch: pytest.MonkeyPatch, pack: Path) -> None:
    """Point the CLI's vendored-matrix resolution at the fixture pack AND
    seal the MCP smoke probe behind the injectable seam.

    ``doctor heal`` builds its Healer against the vendored copy (resolve
    ladder, no CLI override — the matrix is release-pinned); tests patch
    the same ``resolve_him_matrix`` seam the HIM-surface tests use. The
    probe patch is NOT cosmetic: ``--apply`` runs the composite verifier,
    whose default leg-2 spawns a real ``vesma mcp-server`` subprocess —
    a real server must NEVER spawn under tests (hermeticity discipline),
    and its startup timing made the suite order-dependent (flake 2026-12-18).
    """
    monkeypatch.setattr(
        "vesma.cli.healer.him_reader.resolve_him_matrix",
        lambda pack_root=None: pack / "him.json",
    )
    monkeypatch.setattr(
        "vesma.cli.healer.probe_mcp_server",
        lambda vesma_bin=None, timeout_s=15: McpProbeResult(
            True, 3, "initialize ok, tools/list = 3 tool(s) (seam)"
        ),
    )


class TestCli:
    """`vesma doctor heal`: dry-run DEFAULT, --apply executes, honest exits."""

    def test_doctor_fix_never_heals_and_never_backs_up(
        self, heal_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Zero hidden fix↔healer coupling: with heal candidates sitting on
        the skills surfaces (and orphan rows in the pre-fix WARN detail),
        `doctor fix` runs only its OWN legs — the deploy-map orphan gets
        cleared by `update`, no backup directory and no heal journal ever
        appears, and the skills surfaces themselves are left as they were.

        NOTE: no STAMPED duplicate sits in ``~/.agents/skills`` here on
        purpose — fix's ``update`` leg carries the ratified 6.23.3 carrier
        sweep, which deletes stamped flat copies IN PLACE (unbacked;
        that pre-existing demolish semantics is exactly the defect class
        the healer repairs recoverably). The boundary under pin: fix
        never RELOCATES anything into the healer's backups, foreign and
        retired-surface content survives byte-identical.
        """
        home, _pack = heal_env
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.setattr(
            "vesma.cli.agent_wiring.DEFAULT_AGENTS_DIR", home / ".copilot" / "agents"
        )
        _install_vscode_carrier(home)
        keeper = _seed_flat_skill(home, ".agents/skills/keeper/note.md", "user's own\n")
        copilot_legacy = _seed_stamped(home, ".copilot/skills/vesma-legacy/SKILL.md")
        keeper_before = keeper.read_text(encoding="utf-8")
        copilot_before = copilot_legacy.read_text(encoding="utf-8")
        ghost = home / ".copilot" / "instructions" / "vesma-ghost.md"
        ghost.parent.mkdir(parents=True)
        ghost.write_text(stamp_content("# ghost doc\n", "6.0.0"), encoding="utf-8")

        result = runner.invoke(app, ["doctor", "fix"])

        assert "Traceback" not in result.output
        assert not (home / ".local" / "share" / "vesma" / "backups").exists(), (
            "fix never creates the healer's backup root"
        )
        assert not (home / ".local" / "share" / "vesma" / "backups" / "heal-journal.jsonl").exists()
        assert keeper.read_text(encoding="utf-8") == keeper_before, (
            "the skills surface content is never moved/edited by fix"
        )
        assert copilot_legacy.read_text(encoding="utf-8") == copilot_before, (
            "the retired surface is never touched by fix"
        )
        assert not ghost.exists(), "fix's own orphan leg still works (deploy-map scope)"

    def test_help_names_dry_run_default(self) -> None:
        result = runner.invoke(app, ["doctor", "heal", "--help"])
        assert result.exit_code == 0
        body = " ".join(line.strip() for line in result.output.splitlines() if line.strip())
        # The docstring's FIRST sentence names the default before the body:
        # the operator sees «dry-run by default» before anything else.
        assert "Preview the heal plan (dry-run by default); pass --apply to execute." in body, body[
            :400
        ]

    def test_default_is_dry_run_zero_mutations(self, heal_env: tuple[Path, Path]) -> None:
        home, _pack = heal_env
        _install_vscode_carrier(home)
        stamped = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        result = runner.invoke(app, ["doctor", "heal", "--home", str(home)])

        assert result.exit_code == 0, result.output
        assert stamped.exists(), "dry-run moves nothing"
        assert not (home / ".local" / "share" / "vesma" / "backups").exists(), (
            "a dry-run never creates the backups root"
        )
        assert "Would heal 1 duplicate(s)" in result.output
        assert "verify after restart" in result.output, "the restart note ALWAYS rides"

    def test_apply_executes_and_exits_zero(self, heal_env: tuple[Path, Path]) -> None:
        home, _pack = heal_env
        _install_vscode_carrier(home)
        stamped = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        result = runner.invoke(app, ["doctor", "heal", "--home", str(home), "--apply"])

        assert result.exit_code == 0, result.output
        assert not stamped.exists()
        assert (home / ".local" / "share" / "vesma" / "backups").is_dir()
        assert "verify 2-mcp-probe" in result.output

    def test_refusal_exit_one(
        self, heal_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, pack = heal_env
        _patch_vendored_matrix(monkeypatch, pack)
        (pack / "him.json").write_text(
            json.dumps(_matrix({"vscode-copilot": [_surface("~/.agents/mcp.json")]})),
            encoding="utf-8",
        )
        result = runner.invoke(app, ["doctor", "heal", "--home", str(home)])
        assert result.exit_code == 1
        assert "refusal" in result.output

    def test_out_of_scope_exit_two(
        self, heal_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, pack = heal_env
        _patch_vendored_matrix(monkeypatch, pack)
        (pack / "him.json").write_text(
            json.dumps(_matrix({"vscode-copilot": [_surface("~/.claude/skills/")]})),
            encoding="utf-8",
        )
        ghost = _seed_stamped(home, ".claude/skills/vesma-ghost/SKILL.md")
        result = runner.invoke(app, ["doctor", "heal", "--home", str(home)])
        assert result.exit_code == 2
        assert "out of scope" in result.output
        assert ghost.exists()

    def test_json_payload_is_machine_readable(self, heal_env: tuple[Path, Path]) -> None:
        home, _pack = heal_env
        _install_vscode_carrier(home)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        result = runner.invoke(app, ["doctor", "heal", "--home", str(home), "--apply", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["mode"] == "apply"
        assert payload["exit_code"] == 0
        assert payload["outcome"]["rolled_back"] is False
        assert len(payload["outcome"]["moved"]) == 1
        assert payload["outcome"]["verify_legs"]["1-stamps-journal"].startswith("OK")
        assert payload["outcome"]["restart_note"].startswith("verify after restart")

    def test_copilot_skills_surface_healable_after_retire(
        self, heal_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A2 triple-surface closure: stamped copies in ~/.copilot/skills —
        retired from the deploy map — are exactly the healer's sample."""
        home, pack = heal_env
        _patch_vendored_matrix(monkeypatch, pack)
        _install_vscode_carrier(home)
        legacy = _seed_stamped(home, ".copilot/skills/vesma-recall/SKILL.md")
        content = legacy.read_text(encoding="utf-8")

        result = runner.invoke(app, ["doctor", "heal", "--home", str(home), "--apply", "--json"])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        surfaces = {row["surface"]: row for row in payload["plan"]["surfaces"]}
        assert surfaces["~/.copilot/skills"]["carrier_present"] is True
        assert len(payload["outcome"]["moved"]) == 1
        moved_src, moved_dest = payload["outcome"]["moved"][0]
        assert moved_src == str(legacy.parent)
        assert Path(moved_dest, "SKILL.md").read_text(encoding="utf-8") == content
