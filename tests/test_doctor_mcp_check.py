"""Issue #467 — ``vesma doctor``'s MCP-config check is registry-driven.

The generic MCP check scans every target the integration registry
(``integrations/targets.yaml``) declares with an ``mcp.config`` — JSON
surfaces in their declared shape, the Codex TOML config via stdlib
``tomllib`` — and counts ONLY the ``vesma`` key as a registration (6.0
clean sheet). A stale legacy ``mnemos`` entry is foreign data: it never
turns the check green, but it IS reported as a diagnostic so the operator
can clean it up. Report-only: the check never writes or migrates configs.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vesma.cli.doctor import CheckStatus, _check_mcp_server


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


# Registry JSON MCP surfaces: target name → (config path under home, servers key path).
_JSON_SURFACES: dict[str, tuple[str, tuple[str, ...]]] = {
    "cursor": (".cursor/mcp.json", ("mcpServers",)),
    "agents": (".agents/mcp.json", ("mcpServers",)),
    "claude-code": (".claude.json", ("mcpServers",)),
    "windsurf": (".codeium/windsurf/mcp_config.json", ("mcpServers",)),
    "zcode": (".zcode/cli/config.json", ("mcp", "servers")),
    "opencode": (".config/opencode/opencode.json", ("mcp",)),
}

KEYGENS = ["vesma", "mnemos", "both", "absent"]


def _write_json_surface(home: Path, rel: str, key_path: tuple[str, ...], keygen: str) -> None:
    """Write one JSON MCP config carrying the given key generation."""
    cfg: dict = {}
    node = cfg
    for key in key_path[:-1]:
        node[key] = {}
        node = node[key]
    servers: dict = {}
    if keygen in ("vesma", "both"):
        servers["vesma"] = {"command": "vesma", "args": ["mcp-server"]}
    if keygen in ("mnemos", "both"):
        servers["mnemos"] = {"command": "vesma", "args": ["mcp-server"]}
    node[key_path[-1]] = servers
    dest = home / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(cfg), encoding="utf-8")


def _write_codex_toml(home: Path, keygen: str) -> None:
    lines: list[str] = []
    if keygen in ("vesma", "both"):
        lines += ["[mcp_servers.vesma]", 'command = "vesma"', 'args = ["mcp-server"]', ""]
    if keygen in ("mnemos", "both"):
        lines += ["[mcp_servers.mnemos]", 'command = "vesma"', 'args = ["mcp-server"]', ""]
    dest = home / ".codex" / "config.toml"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines), encoding="utf-8")


# ── Fake-home matrix: JSON surface x key generation ──────────────────────────


@pytest.mark.parametrize("keygen", KEYGENS)
@pytest.mark.parametrize(("target", "spec"), sorted(_JSON_SURFACES.items()))
def test_json_surface_keygen_matrix(
    fake_home: Path, target: str, spec: tuple[str, tuple[str, ...]], keygen: str
) -> None:
    rel, key_path = spec
    _write_json_surface(fake_home, rel, key_path, keygen)
    result = _check_mcp_server()
    if keygen == "vesma":
        assert result.status == CheckStatus.PASS
        assert f"{target}: vesma key" in result.detail
        assert "stale legacy mnemos key" not in result.detail
    elif keygen == "mnemos":
        assert result.status == CheckStatus.WARN, "the legacy key is not a registration in 6.0"
        assert "not registered in any known harness" in result.detail
        assert f"{target}: stale legacy mnemos key" in result.detail
        assert "vesma integration setup" in result.detail
    elif keygen == "both":
        assert result.status == CheckStatus.PASS
        assert f"{target}: vesma key" in result.detail
        assert "stale legacy mnemos key present" in result.detail
    else:
        assert result.status == CheckStatus.WARN
        assert "not registered in any known harness" in result.detail


@pytest.mark.parametrize("keygen", KEYGENS)
def test_codex_toml_keygen_matrix(fake_home: Path, keygen: str) -> None:
    _write_codex_toml(fake_home, keygen)
    result = _check_mcp_server()
    if keygen == "vesma":
        assert result.status == CheckStatus.PASS
        assert "codex: vesma key" in result.detail
        assert "stale legacy mnemos key" not in result.detail
    elif keygen == "mnemos":
        assert result.status == CheckStatus.WARN
        assert "codex: stale legacy mnemos key" in result.detail
        assert "vesma integration setup" in result.detail
    elif keygen == "both":
        assert result.status == CheckStatus.PASS
        assert "codex: vesma key" in result.detail
        assert "stale legacy mnemos key present" in result.detail
    else:
        assert result.status == CheckStatus.WARN


# ── Whole-host verdicts ───────────────────────────────────────────────────────


def test_fully_migrated_host_reports_green(fake_home: Path) -> None:
    """Every registry MCP surface carries the brand-primary ``vesma`` key."""
    for rel, key_path in _JSON_SURFACES.values():
        _write_json_surface(fake_home, rel, key_path, "vesma")
    _write_codex_toml(fake_home, "vesma")
    bridge = fake_home / ".pi" / "agent" / "extensions" / "vesma-mcp.ts"
    bridge.parent.mkdir(parents=True)
    bridge.write_text("// vesma MCP bridge extension\n", encoding="utf-8")

    result = _check_mcp_server()

    assert result.status == CheckStatus.PASS
    # The legacy-note phrases are exact — asserting them verbatim keeps the
    # check immune to tmp-path substrings ("migrated") in the detail.
    assert "LEGACY mnemos key only" not in result.detail
    assert "stale legacy mnemos key" not in result.detail
    assert "migrate to vesma" not in result.detail
    for target in _JSON_SURFACES:
        assert f"{target}: vesma key" in result.detail
    assert "codex: vesma key" in result.detail
    assert "pi: MCP bridge deployed" in result.detail


def test_legacy_only_host_is_warn_with_migration_hint(fake_home: Path) -> None:
    """A host still carrying only the pre-6.0 generation: WARN + cleanup hint.

    The legacy key is foreign data in 6.0 — it never counts as registered,
    but the doctor names it so the operator can remove the stale entry.
    """
    _write_json_surface(fake_home, ".cursor/mcp.json", ("mcpServers",), "mnemos")
    result = _check_mcp_server()
    assert result.status == CheckStatus.WARN
    assert "cursor: stale legacy mnemos key" in result.detail
    assert "vesma integration setup" in result.detail


def test_unreadable_config_is_reported_not_fatal(fake_home: Path) -> None:
    dest = fake_home / ".cursor" / "mcp.json"
    dest.parent.mkdir(parents=True)
    dest.write_text("{not json", encoding="utf-8")
    result = _check_mcp_server()
    assert result.status == CheckStatus.WARN
    assert "cursor: config unreadable" in result.detail
    assert "not registered in any known harness" in result.detail


def test_check_is_report_only(fake_home: Path) -> None:
    """No config anywhere → the check creates nothing (report-only contract)."""
    result = _check_mcp_server()
    assert result.status == CheckStatus.WARN
    assert list(fake_home.iterdir()) == [], "the check must never write anything"


# ── Legacy well-known VS Code editor surface (single-carrier, 2026-12-08) ─────


@pytest.mark.parametrize("keygen", ["vesma", "mnemos"])
def test_vscode_editor_surface_is_seen(fake_home: Path, keygen: str) -> None:
    """``~/.config/Code/User/mcp.json`` — the editor "Local harness" surface.

    Single-carrier (owner-ratified 2026-12-08): the surface is NOT a
    registration carrier anymore. A vesma key here is a STALE entry —
    reported with the informational, non-blocking wording (the verdict is
    NOT turned green by it — the Copilot harness config decides); a clean
    surface gets no vesma note at all. The legacy mnemos diagnostic stays.
    """
    dest = fake_home / ".config" / "Code" / "User" / "mcp.json"
    dest.parent.mkdir(parents=True)
    servers: dict = {}
    if keygen == "vesma":
        servers["vesma"] = {"command": "vesma", "args": ["mcp-server"]}
    else:
        servers["mnemos"] = {"command": "vesma", "args": ["mcp-server"]}
    dest.write_text(json.dumps({"servers": servers}), encoding="utf-8")

    result = _check_mcp_server()
    editor_label = "vscode-editor (Local harness; upstream removal Feb 2027)"
    if keygen == "vesma":
        # Stale single-carrier data — informational wording, never a green
        # verdict (the harness carrier is not registered on this host).
        # Honest conditional prescription (6.23.4): generic-copilot is NOT
        # detected in this fixture (no prompts/), so NO `vesma integration`
        # command reaches the stale entry — the text says so instead of
        # lying «run update to remove».
        assert result.status == CheckStatus.WARN
        assert (
            "vscode-editor: stale vesma entry — single-carrier since 6.x; "
            "NO `vesma integration` command reaches it while generic-copilot "
            "is undetected"
        ) in result.detail
        # Phase 2 honesty: the healer NEVER removes MCP records (contract
        # §5) — the note must say so instead of promising the heal.
        assert "config files are forbidden to the healer" in result.detail
        assert "Phase 2 heal" not in result.detail
        assert "run `vesma integration update` to remove" not in result.detail
        assert f"{editor_label}: vesma key" not in result.detail
        assert "not registered in any known harness" in result.detail
    else:
        assert result.status == CheckStatus.WARN
        assert f"{editor_label}: stale legacy mnemos key" in result.detail
        assert "stale vesma entry" not in result.detail


def test_vscode_editor_clean_surface_gets_no_note(fake_home: Path) -> None:
    """A clean editor config (foreign servers only) gets NO vesma note.

    Single-carrier: the surface is not scanned for a registration verdict —
    a foreign-only file is silent (only the legacy mnemos diagnostic can
    still name it).
    """
    dest = fake_home / ".config" / "Code" / "User" / "mcp.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(json.dumps({"servers": {"github": {"command": "gh"}}}), encoding="utf-8")

    result = _check_mcp_server()
    assert result.status == CheckStatus.WARN  # nothing registered anywhere
    assert "vscode-editor" not in result.detail, "no editor note on a clean surface"


def test_vscode_editor_corrupt_config_does_not_crash(fake_home: Path) -> None:
    dest = fake_home / ".config" / "Code" / "User" / "mcp.json"
    dest.parent.mkdir(parents=True)
    dest.write_text("{corrupt", encoding="utf-8")

    result = _check_mcp_server()
    editor_label = "vscode-editor (Local harness; upstream removal Feb 2027)"
    assert result.status == CheckStatus.WARN
    assert f"{editor_label}: config unreadable" in result.detail


# ── First-class Copilot harness surface (2026-12 Agent Host shift) ────────────


@pytest.mark.parametrize("keygen", ["vesma", "mnemos"])
def test_copilot_harness_surface_is_seen(fake_home: Path, keygen: str) -> None:
    """``~/.copilot/mcp-config.json`` — the Copilot harness user config.

    Top-level ``mcpServers`` (format ``agents``, auto-discovery default-on)
    — the PRIMARY registration location for the copilot target.
    """
    dest = fake_home / ".copilot" / "mcp-config.json"
    dest.parent.mkdir(parents=True)
    servers: dict = {}
    if keygen == "vesma":
        servers["vesma"] = {"command": "vesma", "args": ["mcp-server"]}
    else:
        servers["mnemos"] = {"command": "vesma", "args": ["mcp-server"]}
    dest.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    result = _check_mcp_server()
    if keygen == "vesma":
        assert result.status == CheckStatus.PASS
        assert "copilot (harness): vesma key" in result.detail
    else:
        assert result.status == CheckStatus.WARN
        assert "copilot (harness): stale legacy mnemos key" in result.detail


def test_copilot_harness_foreign_only_config_is_reported(fake_home: Path) -> None:
    """A harness config with only foreign MCP servers is an honest note, not a hit."""
    dest = fake_home / ".copilot" / "mcp-config.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(json.dumps({"mcpServers": {"github": {"command": "gh"}}}), encoding="utf-8")

    result = _check_mcp_server()
    assert result.status == CheckStatus.WARN
    assert "copilot (harness): config without a vesma entry" in result.detail


def test_copilot_harness_corrupt_config_does_not_crash(fake_home: Path) -> None:
    dest = fake_home / ".copilot" / "mcp-config.json"
    dest.parent.mkdir(parents=True)
    dest.write_text("{corrupt", encoding="utf-8")

    result = _check_mcp_server()
    assert result.status == CheckStatus.WARN
    assert "copilot (harness): config unreadable" in result.detail


def test_registered_surfaces_produce_no_false_nag(fake_home: Path) -> None:
    """The harness carrier decides the verdict; a stale editor entry is noise.

    Single-carrier regression pin: the harness config carries the vesma key
    (the registration) while the editor file still carries the stale entry
    left by an older release — the check is PASS (the carrier is
    registered), the stale-entry wording is present, and neither surface
    ever produces the historical "config without a vesma entry" nag.
    """
    editor = fake_home / ".config" / "Code" / "User" / "mcp.json"
    editor.parent.mkdir(parents=True)
    editor.write_text(
        json.dumps({"servers": {"vesma": {"command": "vesma", "args": ["mcp-server"]}}}),
        encoding="utf-8",
    )
    harness = fake_home / ".copilot" / "mcp-config.json"
    harness.parent.mkdir(parents=True)
    harness.write_text(
        json.dumps({"mcpServers": {"vesma": {"command": "vesma", "args": ["mcp-server"]}}}),
        encoding="utf-8",
    )

    result = _check_mcp_server()
    assert result.status == CheckStatus.PASS
    assert "config without a vesma entry" not in result.detail
    # Honest conditional prescription (6.23.4): generic-copilot is NOT
    # detected in this fixture (no prompts/) — the wording names that
    # instead of the lying blanket «run update to remove».
    assert (
        "vscode-editor: stale vesma entry — single-carrier since 6.x; "
        "NO `vesma integration` command reaches it while generic-copilot "
        "is undetected"
    ) in result.detail
    # Phase 2 honesty: the healer NEVER removes MCP records (contract §5).
    assert "config files are forbidden to the healer" in result.detail
    assert "Phase 2 heal" not in result.detail
    assert "copilot (harness): vesma key" in result.detail


def test_vscode_editor_prescription_when_generic_copilot_detected(fake_home: Path) -> None:
    """The detected-target branch names the working per-target command.

    6.23.4 honesty pin, the OTHER branch of the conditional: with
    ``~/.config/Code/User/prompts`` present the generic-copilot target IS
    detected, so the cleanup leg runs and the prescription truthfully
    names ``vesma integration update --target generic-copilot``.
    """
    editor = fake_home / ".config" / "Code" / "User" / "mcp.json"
    editor.parent.mkdir(parents=True)
    editor.write_text(
        json.dumps({"servers": {"vesma": {"command": "vesma", "args": ["mcp-server"]}}}),
        encoding="utf-8",
    )
    (fake_home / ".config" / "Code" / "User" / "prompts").mkdir()

    result = _check_mcp_server()
    assert (
        "vscode-editor: stale vesma entry — single-carrier since 6.x; "
        "run `vesma integration update --target generic-copilot` to remove "
        "(the target is detected on this machine)"
    ) in result.detail
    assert "NO `vesma integration` command reaches it" not in result.detail


def test_registry_without_mcp_surfaces_is_not_applicable(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pack that declares no MCP-config surfaces at all → PASS (n/a).

    Never WARN: otherwise ``doctor --fix`` would try to "register" against
    paths this registry does not describe (the test_proposals regression).
    """
    import yaml as _yaml

    from vesma.cli.integration import load_targets as _real_load

    pack = fake_home / "pack"
    pack.mkdir()
    (pack / "targets.yaml").write_text(
        _yaml.dump(
            {
                "targets": {
                    "mcp-less": {
                        "detect": [{"path": str(fake_home / "marker")}],
                        "deploy": {"instructions": str(pack / "d") + "/"},
                        "format": "copy",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = _real_load(pack / "targets.yaml")
    monkeypatch.setattr(
        "vesma.cli.integration.load_targets", lambda config_path=None, home=None: cfg
    )
    result = _check_mcp_server()
    assert result.status == CheckStatus.PASS
    assert "check not applicable" in result.detail


# ── Plugin carrier (bootstrap-plugin design, owner-ratified 2026-12-08) ───────


def _install_carrier(home: Path, *, version: str | None = "1.2.3") -> Path:
    """Install a vesma plugin carrier in the published layout under home."""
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
    carrier.mkdir(parents=True, exist_ok=True)
    manifest: dict = {"name": "vesma"}
    if version is not None:
        manifest["version"] = version
    (carrier / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    return carrier


def test_carrier_present_note_without_user_config(fake_home: Path) -> None:
    """A carrier with NO harness config: informational carrier note, no
    reconciliation note; the verdict logic itself is unchanged (nothing
    registered → still WARN — the harness config decides)."""
    _install_carrier(fake_home, version="1.2.3")
    result = _check_mcp_server()
    assert result.status == CheckStatus.WARN
    assert (
        "copilot: plugin carrier detected (agent-plugins/vesma, v1.2.3) — user MCP not written"
    ) in result.detail
    assert "both plugin carrier and user entry present" not in result.detail


def test_carrier_note_omits_version_when_unparseable(fake_home: Path) -> None:
    """A manifest without a parseable version → the note drops the version
    token (the carrier still counts)."""
    _install_carrier(fake_home, version=None)
    result = _check_mcp_server()
    assert (
        "copilot: plugin carrier detected (agent-plugins/vesma) — user MCP not written"
    ) in result.detail
    assert "v1.2.3" not in result.detail


def test_carrier_plus_user_entry_flags_reconciliation(fake_home: Path) -> None:
    """Carrier + harness config BOTH carrying a vesma entry: informational,
    non-blocking reconciliation note — the verdict stays PASS (the harness
    carrier is registered), the entry is never auto-removed by the check."""
    _install_carrier(fake_home)
    dest = fake_home / ".copilot" / "mcp-config.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(
        json.dumps({"mcpServers": {"vesma": {"command": "vesma", "args": ["mcp-server"]}}}),
        encoding="utf-8",
    )
    result = _check_mcp_server()
    assert result.status == CheckStatus.PASS
    assert (
        "both plugin carrier and user entry present — consider "
        "`vesma integration update` reconciliation"
    ) in result.detail
    assert (
        "copilot: plugin carrier detected (agent-plugins/vesma, v1.2.3) — user MCP not written"
    ) in result.detail
    assert dest.exists(), "the check is report-only — the user entry is not removed"


def test_carrier_with_foreign_only_user_entry_no_reconciliation_note(fake_home: Path) -> None:
    """Carrier + harness config with only foreign servers: the carrier note,
    NO reconciliation note (there is no user vesma entry to reconcile)."""
    _install_carrier(fake_home)
    dest = fake_home / ".copilot" / "mcp-config.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(json.dumps({"mcpServers": {"github": {"command": "gh"}}}), encoding="utf-8")
    result = _check_mcp_server()
    assert result.status == CheckStatus.WARN
    assert "plugin carrier detected" in result.detail
    assert "both plugin carrier and user entry present" not in result.detail


def test_no_carrier_no_carrier_note(fake_home: Path) -> None:
    """No carrier installed → no carrier note at all (the harness carrier
    verdict is untouched)."""
    dest = fake_home / ".copilot" / "mcp-config.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(
        json.dumps({"mcpServers": {"vesma": {"command": "vesma", "args": ["mcp-server"]}}}),
        encoding="utf-8",
    )
    result = _check_mcp_server()
    assert result.status == CheckStatus.PASS
    assert "plugin carrier" not in result.detail


# ── zcode-family plugin carrier (one-organism wave, 2026-12-11) ──────────────


def test_zcode_carrier_note_when_carrier_present(fake_home: Path) -> None:
    """The zcode cache carrier surfaces in the MCP check (report-only note)."""
    vesma = fake_home / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma"
    (vesma / "6.19.0" / ".zcode-plugin").mkdir(parents=True)
    (vesma / "6.19.0" / ".zcode-plugin" / "plugin.json").write_text(
        json.dumps({"name": "vesma", "version": "6.19.0"}), encoding="utf-8"
    )
    result = _check_mcp_server()
    assert (
        "zcode: plugin carrier detected (agent-plugins/vesma, v6.19.0) — harness MCP not written"
    ) in result.detail
    assert "both zcode plugin carrier" not in result.detail


def test_zcode_carrier_reconciliation_flag_when_stale_entry(fake_home: Path) -> None:
    """Carrier + a stale vesma record in the zcode harness config → the
    reconciliation flag (report-only; the entry is never auto-removed)."""
    vesma = fake_home / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma"
    (vesma / "6.19.0" / ".zcode-plugin").mkdir(parents=True)
    (vesma / "6.19.0" / ".zcode-plugin" / "plugin.json").write_text(
        json.dumps({"name": "vesma", "version": "6.19.0"}), encoding="utf-8"
    )
    dest = fake_home / ".zcode" / "cli" / "config.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        json.dumps({"mcp": {"servers": {"vesma": {"command": "vesma", "args": ["mcp-server"]}}}}),
        encoding="utf-8",
    )
    result = _check_mcp_server()
    assert result.status == CheckStatus.PASS
    assert "zcode: plugin carrier detected" in result.detail
    assert (
        "both zcode plugin carrier and a harness-config vesma entry present — "
        "consider `vesma integration update` reconciliation"
    ) in result.detail


def test_zcode_carrier_silent_when_absent(fake_home: Path) -> None:
    """No zcode cache carrier → no carrier note at all."""
    dest = fake_home / ".zcode" / "cli" / "config.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        json.dumps({"mcp": {"servers": {"vesma": {"command": "vesma", "args": ["mcp-server"]}}}}),
        encoding="utf-8",
    )
    result = _check_mcp_server()
    assert result.status == CheckStatus.PASS
    assert "zcode: plugin carrier detected" not in result.detail
    assert "both zcode" not in result.detail


# ── zcode-family carrier vs flat skills (carrier-skills wave, 2026-12-14) ─────


def _install_zcode_cache_carrier(home: Path) -> None:
    """Materialize the zcode cache carrier layout (versioned dir + manifest)."""
    vesma = home / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma"
    (vesma / "6.21.0" / ".zcode-plugin").mkdir(parents=True)
    (vesma / "6.21.0" / ".zcode-plugin" / "plugin.json").write_text(
        json.dumps({"name": "vesma", "version": "6.21.0"}), encoding="utf-8"
    )


def _seed_flat_skill(home: Path, rel: str, *, stamped: bool) -> Path:
    """Write a flat skill file under home; optionally vesma-stamped."""
    dest = home / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    stamp = "\n<!-- vesma-integration: v6.21.0 -->\n" if stamped else ""
    dest.write_text(f"# Flat skill\n{stamp}", encoding="utf-8")
    return dest


def test_zcode_carrier_flags_stamped_flat_skills(fake_home: Path) -> None:
    """Carrier + stamped flat skills in a zcode-family skills dir → the
    informational reconciliation note per target (report-only)."""
    _install_zcode_cache_carrier(fake_home)
    _seed_flat_skill(fake_home, ".zcode/skills/vesma-recall/SKILL.md", stamped=True)
    _seed_flat_skill(fake_home, ".agents/skills/vesma-recall/SKILL.md", stamped=True)
    result = _check_mcp_server()
    assert "zcode: 1 stamped flat skill(s) in" in result.detail
    assert "agents: 1 stamped flat skill(s) in" in result.detail
    assert "consider `vesma integration update` reconciliation" in result.detail


def test_zcode_carrier_ignores_unstamped_flat_skills(fake_home: Path) -> None:
    """Foreign (unstamped) flat files are never reported — the sweep and
    the note are stamped-only."""
    _install_zcode_cache_carrier(fake_home)
    _seed_flat_skill(fake_home, ".zcode/skills/user-own/SKILL.md", stamped=False)
    result = _check_mcp_server()
    assert "stamped flat skill(s)" not in result.detail


def test_flat_skills_note_requires_carrier(fake_home: Path) -> None:
    """Stamped flat skills WITHOUT a carrier get no note — the note lives
    in the carrier block (without a carrier the flat layer is the owned,
    correct state, not a reconciliation candidate)."""
    _seed_flat_skill(fake_home, ".zcode/skills/vesma-recall/SKILL.md", stamped=True)
    result = _check_mcp_server()
    assert "zcode: plugin carrier detected" not in result.detail
    assert "stamped flat skill(s)" not in result.detail
