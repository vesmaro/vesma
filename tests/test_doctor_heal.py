"""Phase 2 healer — plan / apply / verify / rollback / TTL pins.

Archcom 2026-12-18 contract v1.1 §4 Phase 2 + amendments A2/A4 (slice
VESMA-R3): the acceptance gate is «100% mv / 0 rm / 0 edits of foreign
content / a re-heal finds nothing / smoke green or auto-rollback». The
pins below hold the healer to exactly that: selection needs the DOUBLE
ownership proof (``vesma-`` prefix + current stamp) AND the duplicate
predicate (a live carrier of an OWNING face carrying a real skills
payload — presence, not freshness; hollow carriers refuse at PLAN with
exit 3, slice VESMA-R13); ``mcp.json`` and any config surface are
refused even when the matrix lies; every move is an atomic ``os.rename``
journaled before the next one runs; a red verifier leg (stamp inventory,
MCP smoke probe, carrier presence with a real skills payload) rolls the
batch back in reverse order; the A4 TTL purge (14 days, age FROM THE
NAME, ownership proof) runs only inside ``--apply`` and only over our
namespaced backup directories.

Hermeticity: every test runs under a fake ``HOME`` (tmp), the extra-homes
env is cleared so the cross-home probe cannot leave the fixture, and the
MCP probe is sealed by an AUTOUSE fixture (``vesma.cli.healer
.probe_mcp_server`` is replaced for every test in this module — a real
``vesma mcp-server`` subprocess is never spawned, not even by CLI-level
``--apply`` tests whose Healer is built without an explicit seam; the
RED tests keep control through the CONSTRUCTOR seam, which overrides
the sealed module default).
"""

from __future__ import annotations

import json
import os
import shutil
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


@pytest.fixture(autouse=True)
def _seal_mcp_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seal the MCP smoke probe for EVERY test in this module (QA-F1).

    ``doctor heal --apply`` runs the composite verifier, whose default
    leg-2 spawns a real ``vesma mcp-server`` subprocess (Popen spy:
    6 spawns over 3 suite runs — the installed release binary, not a
    fixture). A real server must never spawn under tests; the module
    default is replaced here, and a test that needs a RED probe injects
    it through the Healer CONSTRUCTOR seam (which overrides the module
    default), so RED tests stay RED-managed.
    """
    monkeypatch.setattr(
        "vesma.cli.healer.probe_mcp_server",
        lambda vesma_bin=None, timeout_s=15: McpProbeResult(
            True, 3, "initialize ok, tools/list = 3 tool(s) (autouse seal)"
        ),
    )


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


def _build_heal_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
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


@pytest.fixture
def heal_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    return _build_heal_env(tmp_path, monkeypatch)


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


def _install_zcode_cache_carrier(
    home: Path,
    *,
    versions: tuple[str, ...] = ("6.23.5",),
    with_payload: bool = True,
) -> Path:
    """The zcode-cache carrier in the VERSIONED harness layout.

    Each version directory carries ``.zcode-plugin/plugin.json`` and —
    when ``with_payload`` — its own ``skills/`` payload (the real
    6.23.5 shape: payload beside the version's manifest, never in the
    ``vesma`` parent).
    """
    vesma = home / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma"
    for v in versions:
        pkg = vesma / v / ".zcode-plugin"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "plugin.json").write_text(
            json.dumps({"name": "vesma", "version": v}), encoding="utf-8"
        )
        if with_payload:
            skill = vesma / v / "skills" / "vesma-recall" / "SKILL.md"
            skill.parent.mkdir(parents=True, exist_ok=True)
            skill.write_text("# carrier payload skill\n", encoding="utf-8")
    return vesma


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
        # Manifest inside the backup dir — name carries the run_id
        # (two applies in one second must never overwrite each other).
        manifest = dest.parent / f"heal-run-{moves[0]['run_id']}.manifest.json"
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        assert payload["version"] == VERSION
        assert payload["run_id"] == moves[0]["run_id"]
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
        # (review fix round): the OS refusal carries errno/strerror, not
        # just the exception class — an operator can grep the real cause.
        import errno as errno_mod

        assert f"errno {errno_mod.EXDEV}" in outcome.skipped_rows[0]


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

    def test_hollow_carrier_refuses_at_plan_never_reaches_apply(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        """R13 payload-predicate alignment: a HOLLOW owning carrier (manifest
        present, no ``skills/`` payload) is a loud PLAN refusal — carrier
        root + owning-channel repair command in ``plan.hollow_carriers``,
        NO entries, nothing moved, no rollback loop. The R12 live defect
        (plan green → apply → leg 3 RED → auto-rollback, forever) is
        structurally closed: the plan runs the same payload probe leg 3
        re-runs post-apply.
        """
        home, pack = heal_env
        _install_vscode_carrier(home, with_payload=False)
        a = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        healer = _healer(home, pack)

        plan = healer.plan()

        agents = {s.declared: s for s in plan.surfaces}["~/.agents/skills"]
        assert agents.carrier_present is False
        assert agents.carrier_hollow is True
        assert agents.entries == (), "a hollow carrier plans no entries"
        assert len(plan.hollow_carriers) == 1, "one refusal row per refused surface"
        row = plan.hollow_carriers[0]
        assert "~/.agents/skills" in row, "the refused surface is named"
        assert ".vscode" in row, "the carrier path is named"
        assert "skills payload" in row
        assert "vesma-recall" in row, "the refused duplicates are listed"
        assert "hub release train" in row, "the owning-channel repair command is named"

        outcome = healer.apply(plan)

        assert outcome.moved == [] and outcome.rolled_back is False
        assert a.exists(), "the stamped duplicate is never touched under a hollow carrier"

    def test_leg3_red_still_rolls_back_when_payload_vanishes_midflight(
        self, heal_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Defense in depth stays pinned: the plan predicate and leg 3 run
        the SAME probe, and leg 3 remains the TOCTOU net — a carrier whose
        payload vanishes between plan and verify still rolls the batch
        back (RED), byte-identical restore."""
        home, pack = heal_env
        carrier = _install_vscode_carrier(home)
        a = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        content_a = a.read_text(encoding="utf-8")
        calls = {"n": 0}
        real = discover_carriers

        def payload_vanishes_at_verify(probe_home: Path) -> list:
            calls["n"] += 1
            if calls["n"] >= 2:  # plan=1, verify=2 — payload gone by then
                shutil.rmtree(carrier / "skills")
            return real(probe_home)

        monkeypatch.setattr("vesma.cli.healer.discover_carriers", payload_vanishes_at_verify)
        healer = _healer(home, pack)
        plan = healer.plan()
        assert calls["n"] == 1, "the plan probe ran with the payload still present"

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
        assert old.exists(), (
            "QA-F5: expired+proven dir survives the dry-run itself "
            "(scheduled in plan.purges, nothing removed from disk)"
        )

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
    """Point the CLI's vendored-matrix resolution at the fixture pack,
    with the fixture standing in as a TRUSTED provenance root.

    ``doctor heal`` builds its Healer against the vendored copy (resolve
    ladder, no CLI override — the matrix is release-pinned); tests patch
    the same ``resolve_him_matrix`` seam the HIM-surface tests use. The
    provenance gate (:func:`vesma.cli.healer._trusted_matrix_path`) is
    patched along so the fixture pack acts as an explicit trusted root —
    the production equivalent of ``--matrix-root``. Tests that pin the
    gate itself patch ONLY ``resolve_him_matrix`` (see
    TestMatrixProvenance): the real trusted-rung check then sees a
    planted path and refuses.
    (The MCP probe seal lives in the module-level AUTOUSE fixture — every
    test here gets it without opting in.)
    """
    monkeypatch.setattr(
        "vesma.cli.healer.him_reader.resolve_him_matrix",
        lambda pack_root=None: pack / "him.json",
    )
    monkeypatch.setattr(
        "vesma.cli.healer._trusted_matrix_path",
        lambda matrix_root=None: pack / "him.json",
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

    # ── R13: hollow owning carrier = loud plan refusal, distinct exit 3 ──

    def test_hollow_carrier_exit_three_names_repair_command(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        """Dry-run over a hollow owning carrier: exit 3 (the live-gate
        «carrier action required» vocabulary), the row names carrier path
        + repair command, and the run is honest about healing nothing."""
        home, _pack = heal_env
        _install_vscode_carrier(home, with_payload=False)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        result = runner.invoke(app, ["doctor", "heal", "--home", str(home)])

        assert result.exit_code == 3, result.output
        assert "✗ hollow carrier:" in result.output
        assert "hub release train" in result.output, "the repair command is named"
        assert "Nothing to heal — hollow owning carrier(s)" in result.output
        assert "repair it" in result.output

    def test_hollow_carrier_json_payload_carries_exit_three(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        home, _pack = heal_env
        _install_vscode_carrier(home, with_payload=False)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        result = runner.invoke(app, ["doctor", "heal", "--home", str(home), "--json"])

        assert result.exit_code == 3
        payload = json.loads(result.output)
        assert payload["exit_code"] == 3
        assert payload["plan"]["hollow_carriers"], "the machine-readable rows ride"
        assert payload["plan"]["surfaces"][0]["carrier_present"] is False
        assert payload["plan"]["surfaces"][0]["entries"] == []

    def test_hollow_carrier_apply_is_a_no_op_without_mutations(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        """--apply under a hollow carrier: the surfaces it owns planned no
        entries, so nothing moves and no backup root is even created —
        the refusal lived at plan, the rollback loop is gone."""
        home, _pack = heal_env
        _install_vscode_carrier(home, with_payload=False)
        stamped = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        result = runner.invoke(app, ["doctor", "heal", "--home", str(home), "--apply"])

        assert result.exit_code == 3, result.output
        assert stamped.exists(), "nothing moved under a hollow carrier"
        assert not (home / ".local" / "share" / "vesma" / "backups").exists(), (
            "no backup root — the batch never started"
        )
        assert "DEFECT" not in result.output, "a plan refusal is not a verify defect"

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


class TestEntrySymlinks:
    """P2 (review fix round 2026-12-18): an ENTRY that is itself a symlink
    to a stamped directory is never provably ours — the plan-level guard,
    the TOCTOU recheck and the TTL ownership proof all ride the same
    ``_entry_is_stamped_vesma`` one-liner."""

    def test_entry_symlink_to_stamped_dir_is_never_planned(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        home, pack = heal_env
        _install_vscode_carrier(home)
        stash = home / "outside-stash" / "vesma-real" / "SKILL.md"
        stash.parent.mkdir(parents=True)
        stash.write_text(stamp_content("# stamped outside\n", "6.23.1"), encoding="utf-8")
        (home / ".agents" / "skills").mkdir(parents=True)
        link = home / ".agents" / "skills" / "vesma-linked"
        link.symlink_to(stash.parent, target_is_directory=True)

        plan = _healer(home, pack).plan()
        agents = {s.declared: s for s in plan.surfaces}["~/.agents/skills"]
        assert agents.entries == (), "a dir-symlink entry is never planned"
        assert "vesma-linked" in agents.skipped, "honestly named among the kept entries"

        outcome = _healer(home, pack).apply(plan)

        assert outcome.moved == []
        assert outcome.defect is None
        assert not (home / ".local" / "share" / "vesma" / "backups").exists(), (
            "no backup directory is ever created for a symlink-only plan"
        )
        assert link.is_symlink() and stash.exists(), "nothing is touched"


class TestPresenceNotFreshness:
    """QA-F4: the duplicate predicate is PRESENCE, never freshness."""

    def test_fresh_carrier_still_plans_the_transfer(self, heal_env: tuple[Path, Path]) -> None:
        """A carrier at least as new as the release still OWNS the layer —
        the flat copies are still duplicates and still relocate. A
        regression that adds a freshness condition to the predicate (and
        keeps stale duplicates alive under a fresh carrier) fails here."""
        home, pack = heal_env
        _install_vscode_carrier(home, version="9999.0.0")  # >= release 9.9.9
        stamped = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        plan = _healer(home, pack).plan()

        agents = {s.declared: s for s in plan.surfaces}["~/.agents/skills"]
        assert agents.carrier_present
        assert [entry.source for entry in agents.entries] == [stamped.parent], (
            "FRESH carrier — the transfer is still planned (presence, not freshness)"
        )


class TestVersionedZcodeCarrier:
    """R13 leg-3 fix (slice VESMA-R13, owner word 2026-12-21): the
    versioned zcode-cache layout — payload in the WINNING version
    directory, parent carrying only version dirs — plans and verifies
    GREEN. The live R12 loop (probe at the parent → leg 3 RED →
    auto-rollback, forever) is closed at both ends: the plan predicate
    and leg 3 probe the payload root, not the parent."""

    def test_versioned_carrier_plans_and_verifies_green(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        _install_zcode_cache_carrier(home, versions=("6.22.0", "6.23.5"))
        stamped = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        healer = _healer(home, pack)
        plan = healer.plan()

        agents = {s.declared: s for s in plan.surfaces}["~/.agents/skills"]
        assert agents.carrier_present is True and agents.carrier_hollow is False
        assert [entry.source for entry in agents.entries] == [stamped.parent]
        assert plan.hollow_carriers == ()

        outcome = healer.apply(plan)

        assert outcome.rolled_back is False
        assert outcome.defect is None
        assert outcome.verify_legs["3-carrier-presence"].startswith("OK"), (
            "leg 3 probes the winning version dir and finds the payload"
        )

    def test_versioned_hollow_carrier_refuses_at_plan_with_repair_command(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        """Version dirs whose payload never shipped (the hollow-cache
        class): the plan refuses loudly and names the zcode-cache repair
        command — ``plugin-sync install``."""
        home, pack = heal_env
        _install_zcode_cache_carrier(home, versions=("6.23.5",), with_payload=False)
        stamped = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        plan = _healer(home, pack).plan()

        agents = {s.declared: s for s in plan.surfaces}["~/.agents/skills"]
        assert agents.carrier_hollow is True and agents.entries == ()
        assert len(plan.hollow_carriers) == 1
        assert "plugin-sync install" in plan.hollow_carriers[0], (
            "the zcode-cache owning-channel repair command is named"
        )
        assert stamped.exists()


class TestHostZcodeSkillsSurface:
    """Phase 3 (owner word 2026-12-21): ``~/.zcode/skills`` — the zcode
    harness's HOST skills surface with its stamped flat copies — joins
    the healable table. Same stamp semantics (vesma-* prefix + stamp),
    owned by the zcode-cache carrier face; the surface simultaneously
    LEAVES the out-of-scope class (the honest doctor removal)."""

    @staticmethod
    def _matrix_with_zcode(pack: Path) -> None:
        (pack / "him.json").write_text(
            json.dumps(
                _matrix(
                    {
                        "vscode-copilot": [_surface("~/.agents/skills/")],
                        "zcode-cli": [_surface("~/.zcode/skills/")],
                    }
                )
            ),
            encoding="utf-8",
        )

    def test_host_zcode_skills_heals_under_versioned_zcode_carrier(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        home, pack = heal_env
        self._matrix_with_zcode(pack)
        _install_zcode_cache_carrier(home, versions=("6.23.5",))
        stamped = _seed_stamped(home, ".zcode/skills/vesma-recall/SKILL.md")

        healer = _healer(home, pack)
        plan = healer.plan()

        zsurface = {s.declared: s for s in plan.surfaces}["~/.zcode/skills"]
        assert zsurface.carrier_present is True
        assert [entry.source for entry in zsurface.entries] == [stamped.parent]
        assert plan.out_of_scope == (), "the surface left the out-of-scope class (Phase 3)"

        outcome = healer.apply(plan)

        assert outcome.rolled_back is False and outcome.defect is None
        assert not stamped.exists(), "the host surface's stamped duplicate relocated"
        assert any(src == stamped.parent for src, _dest in outcome.moved)

    def test_host_zcode_skills_cli_only_is_never_touched(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        self._matrix_with_zcode(pack)
        stamped = _seed_stamped(home, ".zcode/skills/vesma-recall/SKILL.md")

        plan = _healer(home, pack).plan()

        zsurface = {s.declared: s for s in plan.surfaces}["~/.zcode/skills"]
        assert zsurface.carrier_present is False and zsurface.entries == ()
        assert stamped.exists(), "a CLI-only machine never loses its host skills"


class TestMatrixProvenance:
    """SecB/Sec (review fix round 2026-12-18): matrix PROVENANCE gates the
    mutation — a matrix resolved through the loader's CWD/ancestor
    fallback rungs is read-only-safe but never mutation-safe."""

    def test_provenance_trusted_from_repo_source_tree(self) -> None:
        """(18) In the normal layouts (this repo's source tree, or a
        packaged install) the resolved matrix IS a trusted rung — the
        gate never fires for an honest machine."""
        from vesma.cli.healer import _trusted_matrix_path

        trusted = _trusted_matrix_path(None)
        assert trusted is not None, "the vendored matrix resolves to a trusted rung"
        assert trusted.name == "him.json"
        assert "integrations" in trusted.as_posix()

    def test_explicit_matrix_root_is_trusted(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        assert _healer(home, pack).matrix_provenance() == (pack / "him.json")

    def test_apply_refuses_planted_cwd_matrix(self, tmp_path: Path) -> None:
        """A CWD-planted him.json: dry-run may READ it, apply REFUSES."""
        planted = tmp_path / "cwd" / "integrations" / "him.json"
        planted.parent.mkdir(parents=True)
        planted.write_text(json.dumps(_matrix({})), encoding="utf-8")
        home = tmp_path / "home"
        home.mkdir()

        import vesma.cli.healer as healer_mod

        monkey = pytest.MonkeyPatch()
        monkey.setattr(
            "vesma.cli.healer.him_reader.resolve_him_matrix",
            lambda pack_root=None: planted,
        )
        try:
            healer = healer_mod.Healer(home, version=VERSION)
            plan = healer.plan()  # read-only: proceeds
            assert plan.matrix_schema_version == 2
            with pytest.raises(healer_mod.HealerRefusedError):
                healer.apply(plan)
        finally:
            monkey.undo()

    def test_cli_apply_refuses_planted_matrix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CLI-level SecB pin: --apply over a planted matrix → exit 1,
        machine untouched; the dry-run of the SAME matrix renders with a
        provenance warning line."""
        planted = tmp_path / "integrations" / "him.json"
        planted.parent.mkdir(parents=True)
        planted.write_text(
            json.dumps(_matrix({"vscode-copilot": [_surface("~/.agents/skills/")]})),
            encoding="utf-8",
        )
        home = tmp_path / "home"
        home.mkdir()
        (home / ".agents" / "skills").mkdir(parents=True)
        _install_vscode_carrier(home)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        monkeypatch.setattr(
            "vesma.cli.healer.him_reader.resolve_him_matrix",
            lambda pack_root=None: planted,
        )
        # NOTE: _trusted_matrix_path is deliberately NOT patched here —
        # the real trusted-rung check must see the planted path.

        dry = runner.invoke(app, ["doctor", "heal", "--home", str(home)])
        assert dry.exit_code == 0, dry.output
        assert "matrix provenance unproven" in dry.output

        applied = runner.invoke(app, ["doctor", "heal", "--home", str(home), "--apply"])
        assert applied.exit_code == 1
        assert "mutation gate" in applied.output
        assert not (home / ".local" / "share" / "vesma" / "backups").exists()


class TestFsHardening:
    """SecC (review fix round 2026-12-18): the healer's own state rides the
    repo fs-hardening convention — backups root 0700, journal and manifest
    0600 (``vesma.fs_hardening`` helpers, narrow-if-wider)."""

    def test_backup_state_is_private(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        _install_vscode_carrier(home)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        outcome = _healer(home, pack).apply(_healer(home, pack).plan())

        assert outcome.moved
        backups = home / ".local" / "share" / "vesma" / "backups"
        assert backups.stat().st_mode & 0o777 == 0o700
        assert (backups / "heal-journal.jsonl").stat().st_mode & 0o777 == 0o600
        manifest = next(backups.glob("skills-prune-*/heal-run-*.manifest.json"))
        assert manifest.stat().st_mode & 0o777 == 0o600


class TestManifestOwnership:
    """CR (review fix round): the per-run manifest name carries the run_id —
    two applies never overwrite each other's record — and the TTL
    ownership proof accepts BOTH the current and the legacy manifest
    names."""

    def test_proof_accepts_run_id_manifest_and_legacy_name(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        home, pack = heal_env
        _install_vscode_carrier(home)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        outcome = _healer(home, pack).apply(_healer(home, pack).plan())

        backup_dir = outcome.moved[0][1].parent
        assert outcome.manifest_path is not None
        assert outcome.manifest_path.name == (
            f"heal-run-{json.loads(outcome.manifest_path.read_text(encoding='utf-8'))['run_id']}"
            ".manifest.json"
        )
        healer = _healer(home, pack)
        assert healer._ownership_proof(backup_dir) == "heal-run manifest present"
        legacy = backup_dir / "heal-run.manifest.json"
        outcome.manifest_path.rename(legacy)
        assert healer._ownership_proof(backup_dir) == "heal-run manifest present", (
            "older backups keep proving ownership via the legacy exact name"
        )


def _leg1_report(healer: Healer, resolved: Path, tolerated: set[str], moved) -> str:
    from vesma.cli.healer import HealSurfacePlan

    surface = HealSurfacePlan(
        declared="~/.agents/skills",
        resolved=resolved,
        owning_faces=frozenset({"vscode"}),
    )
    return healer._verify_stamps(
        run_id="pin-run",
        healed_surfaces=(surface,),
        tolerated={"~/.agents/skills": tolerated},
        moved=moved,
    )


class TestVerifierLeg1Red:
    def test_leftover_stamped_entry_is_red(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        healer = _healer(home, pack)

        report = _leg1_report(healer, home / ".agents" / "skills", set(), ())

        assert report.startswith("RED"), report
        assert "vesma-recall" in report

    def test_missing_journal_line_is_red(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        healer = _healer(home, pack)
        ghost_dest = home / "nowhere" / "vesma-recall"

        report = _leg1_report(
            healer,
            home / ".agents" / "skills",
            set(),
            ((home / ".agents" / "skills" / "vesma-recall", ghost_dest),),
        )

        assert report.startswith("RED"), report
        assert "journal incomplete" in report

    def test_clean_surface_and_full_journal_is_ok(self, heal_env: tuple[Path, Path]) -> None:
        home, pack = heal_env
        healer = _healer(home, pack)

        report = _leg1_report(healer, home / ".agents" / "skills", set(), ())

        assert report.startswith("OK"), report


class TestTtlJournalAndForeignGrammar:
    """CR (7) + QA-F2 (review fix round): the TTL purge journals the OUTCOME
    (never a removal that did not happen), and the grammar regex is the
    ONLY namespace gate — a parseable date suffix without the grammar
    never gets purged."""

    def test_failed_rmtree_journals_ttl_purge_failed(
        self, heal_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, pack = heal_env
        backups = home / ".local" / "share" / "vesma" / "backups"
        old_name = "skills-prune-" + (
            datetime.now(UTC) - timedelta(days=HEALER_BACKUP_TTL_DAYS + 2)
        ).strftime("%Y%m%dT%H%M%SZ")
        old = self._make_backup(home, old_name, stamped=True)

        import errno as errno_mod

        import vesma.cli.healer as healer_mod

        def refused_rmtree(path: object) -> None:
            raise OSError(errno_mod.EACCES, "Permission denied")

        monkeypatch.setattr(healer_mod.shutil, "rmtree", refused_rmtree)
        outcome = _healer(home, pack).apply(_healer(home, pack).plan())

        assert old.exists(), "the directory stays"
        assert outcome.purged == []
        assert any("ttl-purge-failed" in row for row in outcome.skipped_rows)
        lines = [
            json.loads(line)
            for line in (backups / "heal-journal.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert [line["action"] for line in lines] == ["ttl-purge-failed"], (
            "a failed purge never leaves a '<removed>' line behind"
        )
        assert lines[0]["dest"] == "<remained>"

    def test_non_grammar_name_with_parseable_date_survives(
        self, heal_env: tuple[Path, Path]
    ) -> None:
        """QA-F2: ``vacation-20250101T000000Z`` parses as a date but is NOT
        our namespace grammar — it survives and is named in kept_foreign
        (a regex regression toward date-only matching would purge it)."""
        home, pack = heal_env
        backups = home / ".local" / "share" / "vesma" / "backups"
        vacation = backups / "vacation-20250101T000000Z"
        vacation.mkdir(parents=True)
        (vacation / "photo.txt").write_text("not ours\n", encoding="utf-8")

        plan = _healer(home, pack).plan()

        assert plan.purges == ()
        assert any("vacation-20250101T000000Z" in row for row in plan.kept_foreign)
        assert vacation.exists()

    @staticmethod
    def _make_backup(home: Path, name: str, *, stamped: bool) -> Path:
        backup = home / ".local" / "share" / "vesma" / "backups" / name
        backup.mkdir(parents=True)
        if stamped:
            skill = backup / "vesma-recall" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(stamp_content("# pruned duplicate\n", "6.23.0"), encoding="utf-8")
        return backup


class TestCliExitSemantics:
    """CR (9, review fix round): «0 = clean» never lies — an apply with
    honest skip rows is a WARNING run (exit 2)."""

    def test_apply_with_skipped_rows_exits_two(
        self, heal_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import errno as errno_mod

        import vesma.cli.healer as healer_mod

        home, pack = heal_env
        _patch_vendored_matrix(monkeypatch, pack)
        _install_vscode_carrier(home)
        _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        def exdev_rename(src: object, dst: object) -> None:
            raise OSError(errno_mod.EXDEV, "Invalid cross-device link")

        monkeypatch.setattr(healer_mod.os, "rename", exdev_rename)

        result = runner.invoke(app, ["doctor", "heal", "--home", str(home), "--json", "--apply"])

        assert result.exit_code == 2, result.output
        payload = json.loads(result.output)
        assert payload["exit_code"] == 2
        assert payload["outcome"]["moved"] == []
        assert payload["outcome"]["skipped_rows"], "the honest skip rides the JSON"
        assert payload["outcome"]["defect"] is None, "a skip is a warning, not a defect"


class TestPredicateScalesOnBigMatrix:
    """R2 addendum (review fix round 2026-12-18, anti-regression over the
    enriched matrix — 72 artifact_surface skills faces in main): the
    state_class gate is only the DOOR to the exact-key table. Selection
    of ELEMENTS stays stamp+prefix ONLY, on the two exact keys; every
    other artifact_surface skills surface is out-of-scope rows and never
    enters the plan."""

    @staticmethod
    def _big_matrix_payload() -> dict:
        filler = [
            {
                "kind": "skills",
                "path": f"~/.filler{i:02d}/skills",
                "scope": "user",
                "state_class": "artifact_surface",
                "mutability": "writable",
                "ownership": {"managed_by": "user"},
                "discovery": [{"reader_face": f"harness-{i:02d}", "owner_face": "user"}],
            }
            for i in range(70)
        ]
        newface = {
            "kind": "skills",
            "path": "~/.newface/skills",
            "scope": "user",
            "state_class": "artifact_surface",
            "mutability": "writable",
            "ownership": {"managed_by": "plugin"},
            "discovery": [{"reader_face": "new-harness", "owner_face": "new-unknown-face"}],
        }
        return _matrix(
            {
                "filler-harness": [*filler, newface],
                "vscode-copilot": [_surface("~/.agents/skills/"), _surface("~/.copilot/skills/")],
            }
        )

    def test_only_exact_keys_reach_the_plan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, pack = _build_heal_env(tmp_path, monkeypatch)
        (pack / "him.json").write_text(json.dumps(self._big_matrix_payload()), encoding="utf-8")
        _install_vscode_carrier(home)
        # Stamped duplicates on 5 fillers + the newface surface: named
        # out-of-scope, never planned.
        for i in range(5):
            _seed_stamped(home, f".filler{i:02d}/skills/vesma-filler/SKILL.md")
        _seed_stamped(home, ".newface/skills/vesma-newface/SKILL.md")
        agents_dup = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")
        copilot_dup = _seed_stamped(home, ".copilot/skills/vesma-search/SKILL.md")

        plan = _healer(home, pack).plan()

        assert {s.declared for s in plan.surfaces} == {"~/.agents/skills", "~/.copilot/skills"}
        by_surface = {s.declared: s for s in plan.surfaces}
        assert [e.source for e in by_surface["~/.agents/skills"].entries] == [agents_dup.parent]
        assert [e.source for e in by_surface["~/.copilot/skills"].entries] == [copilot_dup.parent]
        assert len(plan.out_of_scope) == 6, "5 fillers + newface, each naming its stamped entry"
        assert sum("filler" in row for row in plan.out_of_scope) == 5
        assert sum("newface" in row for row in plan.out_of_scope) == 1

    def test_unknown_new_owner_face_is_honest_in_doctor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Doctor side of the R2 addendum: a plugin-managed surface whose
        owner_face token is unknown to the mapping renders an honest
        «unknown» — never a manufactured verdict on the enriched matrix."""
        from vesma.cli.doctor import CheckStatus, _check_him_surfaces

        home, pack = _build_heal_env(tmp_path, monkeypatch)
        (pack / "him.json").write_text(json.dumps(self._big_matrix_payload()), encoding="utf-8")
        (home / ".newface" / "skills").mkdir(parents=True)

        result = _check_him_surfaces(home=home, matrix_root=pack)

        assert result.status is CheckStatus.PASS
        assert (
            "FRESHNESS: unknown — owning face new-unknown-face has no carrier-face mapping"
            in result.detail
        )
        assert "carrier-owned stale" not in result.detail


class TestHostileDiscoveryFieldsIgnored:
    """R2 addendum (review fix round 2026-12-18): the reader validates
    path-safety on ``surface.path`` ONLY — ``discovery[].path`` and
    ``version_source.path`` are forward-tolerated and never consumed. If
    the healer EVER starts consuming those fields, this pin MUST fail
    (hostile paths would flow into planning/moves)."""

    @staticmethod
    def _payload(hostile: bool) -> dict:
        discovery = [
            {
                "reader_face": "vscode-copilot",
                "owner_face": "user",
                **({"path": "/abs/evil"} if hostile else {}),
            },
            {
                "reader_face": "codex-agents",
                "owner_face": "user",
                **({"path": "../evil"} if hostile else {}),
            },
        ]
        version_source = (
            {"kind": "manifest", "path": "../../evil"} if hostile else {"kind": "manifest"}
        )
        surf = _surface("~/.agents/skills/")
        surf["discovery"] = discovery
        surf["version_source"] = version_source
        return _matrix({"vscode-copilot": [surf]})

    def test_hostile_fields_are_forward_tolerated_and_unused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dataclasses import asdict

        from vesma.him import reader as him_reader

        home, pack = _build_heal_env(tmp_path, monkeypatch)
        _install_vscode_carrier(home)
        stamped = _seed_stamped(home, ".agents/skills/vesma-recall/SKILL.md")

        # The reader does NOT refuse the hostile shape (forward tolerance).
        (pack / "him.json").write_text(json.dumps(self._payload(hostile=True)), encoding="utf-8")
        matrix = him_reader.load_him_matrix(pack)
        assert matrix.schema_version == 2

        hostile_plan = _healer(home, pack).plan()

        (pack / "him.json").write_text(json.dumps(self._payload(hostile=False)), encoding="utf-8")
        benign_plan = _healer(home, pack).plan()

        assert hostile_plan == benign_plan, "the healer does not consume discovery/source paths"
        assert [e.source for e in hostile_plan.surfaces[0].entries] == [stamped.parent]
        blob = json.dumps(asdict(hostile_plan), default=str)
        assert "/abs/evil" not in blob and "../evil" not in blob, (
            "hostile tokens must never reach the plan/outcome payload"
        )
