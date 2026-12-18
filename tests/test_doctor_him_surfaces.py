"""Doctor «HIM surfaces» section — read-only attribution tests.

Phase 0 (archcom 2026-12-18): the section attributes surfaces via the
vendored matrix, marks dual-face, carries the FRESHNESS column for
carrier-owned surfaces and classifies vesma stale artifacts
(in-pack outdated / orphan / carrier-owned) with honest prescriptions —
each prescription names the command that ACTUALLY performs it (6.23.4
honesty wave: `update` does remove orphans for the detected targets it
processes, live-verified 2026-12-18, so the orphan wording names that
per-target command; undetected-target surfaces stay unreachable until
the Phase 2 heal). Strictly read-only: no fixture home path is mutated
by the check (pinned by the read-only pin below).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vesma.cli.doctor import CheckStatus, _check_him_surfaces


def _write_matrix(pack: Path, payload: dict) -> None:
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "him.json").write_text(json.dumps(payload), encoding="utf-8")


def _matrix_payload(harnesses: object) -> dict:
    return {"schema_version": 2, "revision": "2026-12-18", "harnesses": harnesses}


def _surface(**overrides: object) -> dict:
    base: dict = {
        "kind": "skills",
        "path": "~/.zcode/skills",
        "scope": "user",
        "state_class": "artifact_surface",
        "mutability": "writable",
        "ownership": {"managed_by": "integration"},
        "discovery": [{"reader_face": "zcode-cli", "owner_face": "vesma-integration"}],
    }
    base.update(overrides)
    return base


def _check(home: Path, matrix_root: Path) -> object:
    return _check_him_surfaces(home=home, matrix_root=matrix_root)


class TestRefusals:
    def test_matrix_absent_skips(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("vesma.him.reader.resolve_him_matrix", lambda pack_root=None: None)
        result = _check(tmp_path, tmp_path / "integrations")
        assert result.status is CheckStatus.SKIP
        assert "not vendored" in result.detail

    def test_guard_newer_schema_warns_fail_closed(self, tmp_path: Path) -> None:
        from vesma.him import KNOWN_SCHEMA_MAJOR

        pack = tmp_path / "integrations"
        payload = _matrix_payload({})
        payload["schema_version"] = KNOWN_SCHEMA_MAJOR + 1
        _write_matrix(pack, payload)
        result = _check(tmp_path, pack)
        assert result.status is CheckStatus.WARN
        assert "fail-closed" in result.detail

    def test_corrupt_json_warns(self, tmp_path: Path) -> None:
        pack = tmp_path / "integrations"
        pack.mkdir(parents=True)
        (pack / "him.json").write_text("{broken", encoding="utf-8")
        result = _check(tmp_path, pack)
        assert result.status is CheckStatus.WARN
        assert "not valid JSON" in result.detail


class TestAttribution:
    def test_surface_row_attribution_and_dual_face(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        pack = tmp_path / "integrations"
        _write_matrix(
            pack,
            _matrix_payload(
                {
                    "zcode-cli": {"surfaces": [_surface()]},
                }
            ),
        )
        (tmp_path / ".zcode" / "skills").mkdir(parents=True)
        result = _check(tmp_path, pack)
        assert result.status is CheckStatus.PASS
        assert "1 surface(s) attributed" in result.detail
        assert "reads:zcode-cli" in result.detail
        assert "owns:vesma-integration" in result.detail
        assert "managed_by:integration" in result.detail
        assert "class:artifact_surface" in result.detail

    def test_dual_face_marked_across_harnesses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        pack = tmp_path / "integrations"
        shared = "~/.agents/skills"
        _write_matrix(
            pack,
            _matrix_payload(
                {
                    "vscode-copilot": {
                        "surfaces": [
                            _surface(path=shared, discovery=[{"reader_face": "vscode-copilot"}])
                        ],
                    },
                    "codex-agents": {
                        "surfaces": [
                            _surface(path=shared, discovery=[{"reader_face": "codex-agents"}])
                        ],
                    },
                }
            ),
        )
        (tmp_path / ".agents" / "skills").mkdir(parents=True)
        result = _check(tmp_path, pack)
        assert result.status is CheckStatus.PASS
        assert "2 surface(s) attributed" in result.detail
        assert "[dual-face]" in result.detail

    def test_vendor_state_row_carries_never_edit_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        pack = tmp_path / "integrations"
        _write_matrix(
            pack,
            _matrix_payload(
                {
                    "vscode": {
                        "surfaces": [
                            _surface(
                                kind="mcp",
                                path="~/.config/Code/User/mcp.json",
                                state_class="vendor_state",
                                mutability="read_only",
                                ownership={"managed_by": "external"},
                                discovery=[{"reader_face": "vscode-editor"}],
                            )
                        ]
                    },
                }
            ),
        )
        cfg = tmp_path / ".config" / "Code" / "User"
        cfg.mkdir(parents=True)
        (cfg / "mcp.json").write_text('{"servers": {}}', encoding="utf-8")
        result = _check(tmp_path, pack)
        assert result.status is CheckStatus.PASS
        assert "class:vendor_state" in result.detail
        assert "never edit manually" in result.detail

    def test_carrier_freshness_stale_names_owning_channel(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        pack = tmp_path / "integrations"
        _write_matrix(
            pack,
            _matrix_payload(
                {
                    "zcode-cli": {
                        "surfaces": [
                            _surface(
                                kind="mcp",
                                path="~/.zcode/cli/config.json",
                                state_class="vendor_state",
                                mutability="read_only",
                                ownership={"managed_by": "plugin"},
                                discovery=[
                                    {"reader_face": "zcode-cli", "owner_face": "zcode-carrier"}
                                ],
                            )
                        ]
                    },
                }
            ),
        )
        carrier = tmp_path / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins"
        manifest = carrier / "vesma" / "6.0.0" / ".zcode-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"name": "vesma", "version": "6.0.0"}', encoding="utf-8")
        (tmp_path / ".zcode" / "cli" / "config.json").write_text("{}", encoding="utf-8")
        result = _check(tmp_path, pack)
        assert result.status is CheckStatus.WARN
        assert "carrier-owned stale" in result.detail
        assert "FRESHNESS: stale" in result.detail
        assert "plugin-sync install" in result.detail
        assert "will NOT refresh" in result.detail


class TestStaleClasses:
    def test_inpack_outdated_gets_update_prescription(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma import __version__
        from vesma.cli.integration import (
            ArtefactKind,
            IntegrationManager,
            load_targets,
            make_stamp,
        )

        monkeypatch.setenv("HOME", str(tmp_path))
        pack = tmp_path / "integrations"
        _write_matrix(pack, _matrix_payload({}))
        skills = tmp_path / ".copilot" / "skills"
        skills.mkdir(parents=True)
        mgr = IntegrationManager(version=__version__, home=tmp_path)
        cfg = load_targets(home=tmp_path)
        target = cfg.get("copilot")
        assert target is not None
        src = sorted(mgr._all_pack_files()[ArtefactKind.SKILLS])[0]
        rel = src.relative_to(mgr.pack_root / "skills")
        dest = target.dest_for("skills", rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(f"{make_stamp('6.0.0')}\ntest\n", encoding="utf-8")
        result = _check(tmp_path, pack)
        assert result.status is CheckStatus.WARN
        assert "in-pack outdated" in result.detail
        assert "run `vesma integration update`" in result.detail

    def test_orphan_gets_per_target_update_prescription(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Orphan wording names the command that ACTUALLY removes it.

        6.23.4 honesty wave: the orphan class is reported for DETECTED
        targets only (the verify loop's scope), and `update` removes
        exactly those orphans (live-verified 2026-12-18) — so the
        prescription names `vesma integration update` with its scope,
        never the stale blanket «update will NOT remove it».
        """
        from vesma.cli.integration import make_stamp

        monkeypatch.setenv("HOME", str(tmp_path))
        pack = tmp_path / "integrations"
        _write_matrix(pack, _matrix_payload({}))
        ghost = tmp_path / ".copilot" / "skills" / "vesma-ghost"
        ghost.mkdir(parents=True)
        (ghost / "SKILL.md").write_text(f"{make_stamp('6.23.2')}\nretired\n", encoding="utf-8")
        result = _check(tmp_path, pack)
        assert result.status is CheckStatus.WARN
        assert "orphan" in result.detail
        assert (
            "no longer in the pack: `vesma integration update` removes it for the "
            "detected targets it processes"
        ) in result.detail
        assert "will NOT remove it" not in result.detail

    def test_read_only_no_fixture_home_mutation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.cli.integration import make_stamp

        monkeypatch.setenv("HOME", str(tmp_path))
        pack = tmp_path / "integrations"
        _write_matrix(
            pack,
            _matrix_payload(
                {
                    "zcode-cli": {"surfaces": [_surface()]},
                }
            ),
        )
        (tmp_path / ".zcode" / "skills").mkdir(parents=True)
        ghost = tmp_path / ".copilot" / "skills" / "vesma-ghost"
        ghost.mkdir(parents=True)
        (ghost / "SKILL.md").write_text(f"{make_stamp('6.23.2')}\n", encoding="utf-8")

        def snapshot(root: Path) -> dict[Path, tuple[int, int]]:
            return {
                p: (p.stat().st_size, p.stat().st_mtime_ns)
                for p in sorted(root.rglob("*"))
                if p.is_file()
            }

        before = snapshot(tmp_path)
        _check(tmp_path, pack)
        assert snapshot(tmp_path) == before
