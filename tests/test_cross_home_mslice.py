"""M-slice (HIM wave, card aa1ce6cb) — cross-home known_homes MVP.

Pins the design document ``handoff/vesma-mslice-cross-homes-design.md``:

* §2 layout truths — the real hub stores this machine actually produces
  (L2 ``file-…-plugins-vesma-zcode/<hash>/.zcode-plugin/plugin.json`` and
  L3 ``installed-plugins/<mkt>/vesma/.zcode-plugin/plugin.json``) MUST be
  detected; L5 (numeric synced-customization ids) must NOT be.
* §3.B hybrid detection — registry-first (``installed_plugins.json`` /
  ``cache.json``: advisory, fail-soft, containment-checked) with the
  extended file scan; manifest POSITION is a provenance field on
  ``PluginCarrier``.
* §3.A known_homes up-search: a container home (``…/.distrobox/<box>/home``)
  anchors the machine host home and its sibling boxes — read-only,
  uid-guarded, capped (security-class invariants, pinned here).
* §3.C carrier-shadow fail-close: a bare ``update``/``setup`` (no explicit
  ``--target``) never deploys the flat layer beside an UNDETECTED
  carrier-like layout — redirect line + exit 3; ``--target`` overrides.
* §3.D the ``integration prune --home H [--all-homes] [--dry-run] [--yes]``
  verb over the registry-derived flat-skills table (move-only,
  stamped-only, idempotent, symlink-guard unchanged).
* §3.E doctor honesty: cross-home prescriptions name ``--home``/``--target``
  — never the non-executable bare form the shadow gate now refuses.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vesma.cli.integration import (
    CARRIER_EXTRA_HOMES_ENV,
    CROSS_HOME_CAP,
    PluginCarrier,
    carrier_shadow_signal,
    discover_carriers,
    find_copilot_store_carrier,
    find_plugin_carrier,
    find_zcode_plugin_carrier,
    flat_skill_surfaces,
    known_homes,
    load_targets,
    registry_claims,
    stamp_content,
)
from vesma.cli.main import app

runner = CliRunner()

STALE = "5.9.9"  # a same-line (CLI 6.x-era) stale version


@pytest.fixture(autouse=True)
def _no_operator_env_homes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review P2-1: the probes and the prune sweep must NEVER inherit the
    machine's real :data:`CARRIER_EXTRA_HOMES_ENV` in tests — otherwise,
    e.g., ``prune --all-homes --yes`` would WRITE into live homes the
    operator configured outside the fake tree."""
    monkeypatch.delenv(CARRIER_EXTRA_HOMES_ENV, raising=False)


# byte-shape precedent: the VS Code hub slug FORM the live machine
# produces (design §2 L2) — flattened file-marketplace prefix + hash
# install dir. The user/box components are SANITIZED placeholders (review
# S-P3c, CR-032/CR-035: no machine identity in the repo); the load-bearing
# shape is the ``-vesma-zcode`` tail class and the hash child.
L2_SLUG = (
    "file-var-home-USER-distrobox-BOX-home-vscode-agent-plugins-"
    "github-com-Korrnals-agent-plugins-plugins-vesma-zcode"
)
L2_HASH = "1a27f600307"


def _manifest(
    carrier_dir: Path,
    version: str | None,
    *,
    position: str = "plugin.json",
    name: str = "vesma",
    skills: bool = False,
) -> Path:
    payload: dict = {"name": name}
    if version is not None:
        payload["version"] = version
    if skills:
        payload["skills"] = "./skills"
    if position == "plugin.json":
        path = carrier_dir / "plugin.json"
    elif position == ".zcode-plugin":
        path = carrier_dir / ".zcode-plugin" / "plugin.json"
    elif position == ".plugin":
        path = carrier_dir / ".plugin" / "plugin.json"
    else:  # pragma: no cover - fixture typo guard
        raise ValueError(position)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _install_l2(home: Path, version: str = "6.22.0", *, name: str = "vesma") -> Path:
    """L2: VS Code hub slug-store — manifest only under the HASH child's
    ``.zcode-plugin/`` (no top-level ``plugin.json``)."""
    payload = home / ".vscode" / "agent-plugins" / L2_SLUG / L2_HASH
    _manifest(payload, version, position=".zcode-plugin", name=name, skills=True)
    (payload / "skills" / "vesma-bootstrap").mkdir(parents=True)
    (payload / "skills" / "vesma-bootstrap" / "SKILL.md").write_text("# p\n", encoding="utf-8")
    return payload


def _install_l3(home: Path, version: str = "6.23.6") -> Path:
    """L3: Copilot harness store, nested manifest (no top-level plugin.json)."""
    carrier = home / ".copilot" / "installed-plugins" / "agent-plugins" / "vesma"
    _manifest(carrier, version, position=".zcode-plugin", skills=True)
    (carrier / "skills" / "vesma-recall").mkdir(parents=True)
    (carrier / "skills" / "vesma-recall" / "SKILL.md").write_text("# p\n", encoding="utf-8")
    return carrier


def _flat(result: object) -> str:
    """Console output with line wraps collapsed to single spaces."""
    return " ".join(str(getattr(result, "output", result)).split())


def _nows(result: object) -> str:
    """Output with ALL whitespace removed — wrap-immune path asserts."""
    return "".join(str(getattr(result, "output", result)).split())


def _home_tree(home: Path) -> set[Path]:
    """Home snapshot WITHOUT the CLI logger's own ``.vesma/`` state dir —
    the log file is harness startup, never a deploy verb artifact."""
    return {p for p in home.rglob("*") if ".vesma" not in p.parts}


def _fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "box-home") -> Path:
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


def _seed_stamped_skill(home: Path, rel: str, *, version: str = STALE) -> Path:
    dest = home / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(stamp_content(f"# {dest.name}\n", version), encoding="utf-8")
    return dest


# ── B: hybrid detection against the real layout forms (design §2/§3.B) ────────


class TestLayoutDetection:
    def test_l2_hub_slug_store_detected(self, tmp_path: Path) -> None:
        """★ REGRESSION (design §2 L2): today's detector MISSES the
        ``-vesma-zcode`` slug whose hash child keeps the manifest under
        ``.zcode-plugin/``. It must be found, with the manifest position
        and the winning child pinned as provenance/payload."""
        payload = _install_l2(tmp_path)
        found = find_plugin_carrier(tmp_path)
        assert found is not None, "L2 hub layout must be detected after the M-slice"
        assert found.root == tmp_path / ".vscode" / "agent-plugins" / L2_SLUG
        assert found.version == "6.22.0"
        assert found.manifest_position == ".zcode-plugin"
        assert found.payload == payload

    def test_l3_copilot_nested_manifest_detected(self, tmp_path: Path) -> None:
        """★ REGRESSION (design §2 L3): the copilot store's exact-name
        carrier with the manifest ONLY under ``.zcode-plugin/`` must be
        found (today ``child/plugin.json`` is required → miss)."""
        _install_l3(tmp_path)
        found = find_copilot_store_carrier(tmp_path)
        assert found is not None, "L3 nested manifest must be detected after the M-slice"
        assert found.version == "6.23.6"
        assert found.manifest_position == ".zcode-plugin"

    def test_l2_max_version_child_wins(self, tmp_path: Path) -> None:
        root = tmp_path / ".vscode" / "agent-plugins" / L2_SLUG
        _manifest(root / "aaa111", "6.22.0", position=".zcode-plugin", skills=True)
        winner = root / "bbb222"
        _manifest(winner, "6.23.1", position=".zcode-plugin", skills=True)
        found = find_plugin_carrier(tmp_path)
        assert found is not None and found.version == "6.23.1"
        assert found.payload == winner

    def test_l2_version_from_manifest_not_hash_name(self, tmp_path: Path) -> None:
        _install_l2(tmp_path)
        found = find_plugin_carrier(tmp_path)
        assert found is not None
        assert found.version == "6.22.0"  # the hash dir name is NOT the version

    def test_l4_flat_manifest_still_detected(self, tmp_path: Path) -> None:
        """L4 unchanged: the top-level plugin.json keeps its position value."""
        carrier = tmp_path / ".copilot" / "installed-plugins" / "korrnals" / "vesma"
        _manifest(carrier, STALE)
        found = find_copilot_store_carrier(tmp_path)
        assert found is not None and found.version == STALE
        assert found.manifest_position == "plugin.json"

    def test_manifest_in_dir_candidate_order(self, tmp_path: Path) -> None:
        from vesma.cli.integration import _manifest_in_dir

        assert _manifest_in_dir(tmp_path) is None
        _manifest(tmp_path, "1.0.0", position=".zcode-plugin")
        located = _manifest_in_dir(tmp_path)
        assert located is not None and located[1] == ".zcode-plugin"
        top = tmp_path / "plugin.json"
        top.write_text('{"name": "vesma", "version": "1.0.1"}', encoding="utf-8")
        located = _manifest_in_dir(tmp_path)
        assert located is not None and located[1] == "plugin.json"  # top position first

    def test_l5_numeric_synced_dirs_are_not_vesma(self, tmp_path: Path) -> None:
        """L5 (design §2): numeric synced-customization ids with a
        ``.plugin/plugin.json`` for «VS Code Standalone Customizations»
        are NOT a vesma carrier — tails and positions never widen for them."""
        root = tmp_path / ".config" / "Code" / "agentPlugins"
        _manifest(
            root / "vscode-synced-customization-agent-host-copilotcli-33978090" / "48810856",
            "6.23.6",
            position=".plugin",
            name="VS Code Standalone Customizations",
            skills=True,
        )
        assert find_plugin_carrier(tmp_path) is None

    def test_tail_zcode_class_requires_manifest_name_vesma(self, tmp_path: Path) -> None:
        """A foreign product whose hub slug legitimately ends in a
        ``-vesma``-family tail (the gcw-vesma class, risk 2) is NOT our
        carrier: the manifest product NAME must read ``vesma`` too."""
        slug = "file-marketplace-uri-gcw-vesma-zcode"
        child = tmp_path / ".vscode" / "agent-plugins" / slug / "abc123"
        _manifest(child, "0.6.0", position=".zcode-plugin", name="gcw-vesma", skills=True)
        (child / "skills" / "gcw-vesma-x").mkdir(parents=True)
        assert find_plugin_carrier(tmp_path) is None

    def test_is_carrier_dir_name_classes(self) -> None:
        from vesma.cli.integration import _is_carrier_dir_name

        assert _is_carrier_dir_name("vesma")
        assert _is_carrier_dir_name("vesma-zcode")
        assert _is_carrier_dir_name("prefix-vesma")
        assert _is_carrier_dir_name("file-uri-plugins-vesma-zcode")
        assert not _is_carrier_dir_name("myvesma")  # contains, not tailed
        assert not _is_carrier_dir_name("vesmazcode")
        assert not _is_carrier_dir_name("prefix-vesma-zcode-other")
        assert not _is_carrier_dir_name("gcw-zcode")


# ── B: registry hybrid (advisory, fail-soft) ─────────────────────────────────


def _installed_plugins(home: Path, rows: object) -> Path:
    f = home / ".zcode" / "cli" / "plugins" / "installed_plugins.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"version": 1, "plugins": rows}), encoding="utf-8")
    return f


def _vesma_registry_row(install_path: Path, version: str = "6.23.6") -> dict:
    # byte-shape of the live registry row (probed 2026-12-23)
    return {
        "id": "vesma@agent-plugins",
        "name": "vesma",
        "marketplace": "agent-plugins",
        "version": version,
        "installPath": str(install_path),
        "installedAt": "2026-12-17T16:53:51.604Z",
        "updatedAt": "2026-12-21T14:34:51.694Z",
        "scope": "user",
        "source": "./plugins/vesma/zcode",
        "cacheTransactionId": "3dc9965a-8c23-44e1-91e5-fd4a02075532",
    }


class TestRegistryHybrid:
    def test_registry_claim_does_not_duplicate_file_sighting(self, tmp_path: Path) -> None:
        """The hollow zcode-cache ``vesma`` dir is a presence carrier
        (existing contract); a registry row for the same face/home must NOT
        fabricate a second sighting."""
        vesma = tmp_path / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma"
        vesma.mkdir(parents=True)  # hollow: no manifests at all
        _installed_plugins(tmp_path, [_vesma_registry_row(vesma)])
        sightings = [s for s in discover_carriers(tmp_path) if s.face == "zcode-cache"]
        assert len(sightings) == 1

    def test_registry_claim_directory_gone_honest_state(self, tmp_path: Path) -> None:
        """Registry claims a vesma install whose path is gone: NOT a
        sighting, but the claim reports ``exists=False`` so the detect
        surface can print the honest «registry says installed, directory
        gone» line (stale carrier, the redirect is not cancelled)."""
        gone = (
            tmp_path / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma" / "6.23.6"
        )
        _installed_plugins(tmp_path, [_vesma_registry_row(gone)])
        claims = registry_claims(tmp_path)
        assert [c.face for c in claims] == ["zcode-cache"]
        assert claims[0].exists is False
        assert claims[0].version == "6.23.6"
        assert [s for s in discover_carriers(tmp_path) if s.face == "zcode-cache"] == []

    def test_registry_claim_with_present_dir_synthesizes_sighting(self, tmp_path: Path) -> None:
        """§3.B registry-first: an installPath whose directory EXISTS but
        whose manifests no file detector proves (deep new layout, manifests
        elsewhere) yields one sighting tagged ``manifest_position='registry'``."""
        install = (
            tmp_path / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma" / "7.0.0"
        )
        # the version dir exists with an UNRECOGNISED manifest position only
        _manifest(install, "7.0.0", position=".plugin", skills=True)
        _installed_plugins(tmp_path, [_vesma_registry_row(install, version="7.0.0")])
        sightings = [s for s in discover_carriers(tmp_path) if s.face == "zcode-cache"]
        assert len(sightings) == 1
        # either the file scan proves it (then position is a manifest
        # position) or the registry synthesises it — never zero, never two.
        assert sightings[0].carrier.version in (None, "7.0.0")
        # hollow zcode-cache dir: find_zcode_plugin_carrier counts presence
        # with version None from the vesma ROOT — the registry must supply
        # the version honestly tagged as its own provenance.
        if sightings[0].carrier.version is None:
            assert sightings[0].carrier.manifest_position is None
            # the reportable version supplement comes from the claim:
            from vesma.cli.integration import carrier_report_version

            assert carrier_report_version(sightings[0], tmp_path) == "7.0.0"
        else:
            assert sightings[0].carrier.version == "7.0.0"

    def test_registry_parse_fail_soft(self, tmp_path: Path) -> None:
        f = tmp_path / ".zcode" / "cli" / "plugins" / "installed_plugins.json"
        f.parent.mkdir(parents=True)
        f.write_text("{not json", encoding="utf-8")
        assert registry_claims(tmp_path) == []
        assert discover_carriers(tmp_path) == []

    def test_registry_claim_outside_store_root_ignored(self, tmp_path: Path) -> None:
        """A row claiming an installPath OUTSIDE the face's store root is
        not trusted (probe containment — registry data is advisory, never a
        claim surface beyond the home tree)."""
        _installed_plugins(tmp_path, [_vesma_registry_row(Path("/tmp/elsewhere/vesma"))])
        assert registry_claims(tmp_path) == []

    def test_vscode_cache_json_uri_shape_makes_no_claims(self, tmp_path: Path) -> None:
        """Live-probed truth (2026-12-23): ``.vscode/agent-plugins/cache.json``
        is a ``[{uri, nonce}]`` marketplace cache, NOT a plugin registry —
        parsing it must yield zero vesma claims and zero exceptions."""
        f = tmp_path / ".vscode" / "agent-plugins" / "cache.json"
        f.parent.mkdir(parents=True)
        f.write_text(
            json.dumps([{"uri": "vscode-source:agent-plugins", "nonce": "abc"}]), encoding="utf-8"
        )
        assert registry_claims(tmp_path) == []

    def test_registry_name_not_vesma_ignored(self, tmp_path: Path) -> None:
        row = _vesma_registry_row(
            tmp_path / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "gcw",
            "0.56.1",
        )
        row["name"] = "gcw"
        _installed_plugins(tmp_path, [row])
        assert registry_claims(tmp_path) == []

    def test_registry_claim_dict_shape_plugins_accepted(self, tmp_path: Path) -> None:
        """Future registry drift: ``plugins`` as a MAPPING of rows parses
        the same (advisory, shape-tolerant)."""
        install = tmp_path / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma"
        install.mkdir(parents=True)
        _installed_plugins(tmp_path, {"vesma@agent-plugins": _vesma_registry_row(install)})
        claims = registry_claims(tmp_path)
        assert [c.face for c in claims] == ["zcode-cache"]
        assert claims[0].exists is True


# ── A: known_homes up-search (§3.A A-2), bounded and guarded ─────────────────


class TestKnownHomesUpsearch:
    def _container_tree(self, tmp_path: Path) -> tuple[Path, Path, Path]:
        """Machine host root + two distrobox homes; the primary IS a
        container home (the live container-box case, sanitized names)."""
        host = tmp_path / "var-home-USER"
        container = host / ".distrobox" / "alpha" / "home"
        sibling = host / ".distrobox" / "beta" / "home"
        container.mkdir(parents=True)
        sibling.mkdir(parents=True)
        return host, container, sibling

    def test_container_home_finds_host_and_siblings(self, tmp_path: Path) -> None:
        host, container, sibling = self._container_tree(tmp_path)
        homes = known_homes(container)
        assert homes[0] == container
        assert host in homes, "A-2 up-search must anchor the machine host home"
        assert sibling in homes, "siblings are globbed from the host root, not only from primary"

    def test_host_launch_order_unchanged(self, tmp_path: Path) -> None:
        primary = tmp_path / "host-home"
        sibling = primary / ".distrobox" / "b" / "home"
        sibling.mkdir(parents=True)
        homes = known_homes(primary)
        assert homes[0] == primary
        assert sibling in homes
        # a NON-container-shaped primary gets no phantom host entry
        assert tmp_path not in homes

    def test_run_host_fallback_when_direct_invisible(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host, container, _sibling = self._container_tree(tmp_path)
        import vesma.cli.integration as integ

        prefix = tmp_path / "run-host"
        alt_host = Path(str(prefix) + str(host))
        alt_host.mkdir(parents=True)
        monkeypatch.setattr(integ, "RUN_HOST_PREFIX", str(prefix))

        real = os.getuid()

        def fake_stat_uid(path: Path) -> int | None:
            p = Path(path)
            if p == host:
                return None  # direct host path unreadable from this mount
            return real if p.exists() else None

        monkeypatch.setattr(integ, "_stat_uid", fake_stat_uid)
        homes = known_homes(container)
        assert alt_host in homes, "/run/host fallback anchors the host when direct is gone"

    def test_uid_guard_skips_foreign_host(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host, container, sibling = self._container_tree(tmp_path)
        import vesma.cli.integration as integ

        real = os.getuid()

        def fake_stat_uid(path: Path) -> int | None:
            if Path(path) == host:
                return real + 12345  # foreign uid
            return real

        monkeypatch.setattr(integ, "_stat_uid", fake_stat_uid)
        homes = known_homes(container)
        assert host not in homes, "a host home owned by another uid is never probed"
        assert sibling not in homes, "the subtree of a rejected host is not globbed either"

    def test_cap_sixteen_homes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        primary = tmp_path / "host-home"
        primary.mkdir()
        for i in range(40):
            (primary / f"e{i}").mkdir()
        extra_str = ":".join(str(primary / f"e{i}") for i in range(40))
        monkeypatch.setenv(CARRIER_EXTRA_HOMES_ENV, extra_str)
        result = known_homes(primary)
        assert len(result) <= CROSS_HOME_CAP
        assert result[0] == primary

    def test_probe_stays_read_only_with_upsearch(self, tmp_path: Path) -> None:
        host, container, sibling = self._container_tree(tmp_path)
        marker = sibling / "existing-only"
        marker.write_text("x", encoding="utf-8")
        known_homes(container)
        assert {p for p in tmp_path.rglob("*")} == {
            host,
            host / ".distrobox",
            host / ".distrobox" / "alpha",
            container,
            host / ".distrobox" / "beta",
            sibling,
            marker,
        }, "the up-search must not create anything"


# ── C: carrier-shadow fail-close (§3.C) ──────────────────────────────────────


def _shadow_trap_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Next-unknown-layout trap: a vesma-like store dir whose manifest the
    detectors do NOT recognise + stamped flat copies in the served home."""
    home = _fake_home(tmp_path, monkeypatch)
    unknown = home / ".vscode" / "agent-plugins" / "hub-next-gen-vesma" / "zz"
    _manifest(unknown, "7.0.0", position=".plugin", skills=True)  # unseen position
    _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
    return home


class TestCarrierShadowSignal:
    def test_signal_requires_all_conditions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        # store-root exists but EMPTY → no vesma-like dirs → no shadow
        (home / ".vscode" / "agent-plugins").mkdir(parents=True)
        _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
        assert carrier_shadow_signal(home) is None
        # add an unrecognized vesma-like dir → shadow fires
        unknown = home / ".vscode" / "agent-plugins" / "hub-next-gen-vesma"
        _manifest(unknown / "zz", "7.0.0", position=".plugin")
        signal = carrier_shadow_signal(home)
        assert signal is not None
        assert unknown in signal.candidates
        assert any(p.name == "vesma-recall" for p in signal.stamped_flat)
        # stamped copies renamed away → back to None
        (home / ".agents" / "skills" / "vesma-recall").rename(
            home / ".agents" / "skills" / "user-notes"
        )
        assert carrier_shadow_signal(home) is None

    def test_recognized_carrier_disables_shadow(self, tmp_path: Path) -> None:
        """Once B detects the layout (L2), the SAME tree is no longer a
        shadow — the predicate guards the NEXT unknown layout only."""
        home = tmp_path / "h"
        _install_l2(home)
        _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
        assert carrier_shadow_signal(home) is None

    def test_no_store_roots_no_shadow(self, tmp_path: Path) -> None:
        home = tmp_path / "clean"
        _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
        assert carrier_shadow_signal(home) is None


class TestShadowGateCli:
    def test_bare_update_dry_run_exits_three_zero_rows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _shadow_trap_home(tmp_path, monkeypatch)
        before = _home_tree(home)
        result = runner.invoke(app, ["integration", "update", "--home", str(home), "--dry-run"])
        assert result.exit_code == 3, result.output
        out = _flat(result)
        assert "possible undetected carrier layout" in out
        assert "vesma integration detect" in out
        assert "--target" in out
        assert "Updating target" not in out, "zero deploy rows before the gate"
        assert _home_tree(home) == before, "dry-run + gate: nothing written"

    def test_bare_update_applies_gate_not_deploy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _shadow_trap_home(tmp_path, monkeypatch)
        result = runner.invoke(app, ["integration", "update", "--home", str(home)])
        assert result.exit_code == 3, result.output
        assert "Updating target" not in result.output

    def test_explicit_target_overrides_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _shadow_trap_home(tmp_path, monkeypatch)
        result = runner.invoke(
            app, ["integration", "update", "--home", str(home), "--target", "agents"]
        )
        assert result.exit_code == 0, result.output
        assert "Updating target: agents" in _flat(result)

    def test_target_all_is_still_bare(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _shadow_trap_home(tmp_path, monkeypatch)
        result = runner.invoke(
            app, ["integration", "update", "--home", str(home), "--target", "all"]
        )
        assert result.exit_code == 3, result.output

    def test_bare_setup_also_gated(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = _shadow_trap_home(tmp_path, monkeypatch)
        result = runner.invoke(
            app,
            [
                "integration",
                "setup",
                "--home",
                str(home),
                "--dry-run",
                "--no-mcp",
                "--no-wire-agents",
            ],
        )
        assert result.exit_code == 3, result.output
        assert "possible undetected carrier layout" in _flat(result)
        assert "Setting up target" not in _flat(result)

    def test_clean_machine_untouched(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """deploy_self on a machine with NO store roots stays unchanged —
        the gate must not invent itself on clean CLI-only homes."""
        home = _fake_home(tmp_path, monkeypatch)
        (home / ".agents").mkdir()
        result = runner.invoke(app, ["integration", "update", "--home", str(home), "--dry-run"])
        assert result.exit_code == 0, result.output
        assert "carrier layout" not in result.output


# ── C-3: integration detect — machine-readable per-face carrier rows ─────────


class TestDetectCarrierFaces:
    def _prepare(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        home = _fake_home(tmp_path, monkeypatch)
        _manifest(
            home / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma" / "6.23.6",
            "6.23.6",
            position=".zcode-plugin",
            skills=True,
        )
        _install_l2(home)
        _install_l3(home)
        return home

    def test_detect_reports_faces_yes_with_provenance(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = self._prepare(tmp_path, monkeypatch)
        result = runner.invoke(app, ["integration", "detect", "--home", str(home)])
        assert result.exit_code == 0, result.output
        out = _nows(result)
        assert "face=vscode" in out and "carrier=yes" in out
        assert "version=6.22.0" in out
        assert "manifest=.zcode-plugin" in out
        assert "face=copilot-store" in out
        assert "face=zcode-cache" in out

    def test_detect_reports_no_face(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        result = runner.invoke(app, ["integration", "detect", "--home", str(home)])
        assert result.exit_code == 0, result.output
        out = _nows(result)
        assert "face=vscode" in out and "carrier=no" in out

    def test_detect_reports_shadow_and_registry_gone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        unknown = home / ".vscode" / "agent-plugins" / "hub-next-gen-vesma"
        _manifest(unknown / "zz", "7.0.0", position=".plugin")
        _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
        gone = home / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma" / "6.9.9"
        _installed_plugins(home, [_vesma_registry_row(gone, version="6.9.9")])
        result = runner.invoke(app, ["integration", "detect", "--home", str(home)])
        assert result.exit_code == 0, result.output
        assert "registry says installed, directory gone" in _flat(result)
        assert "carrier=shadow" in _nows(result)
        assert str(unknown) in _nows(result)


# ── D: the prune verb over the registry-derived flat table ───────────────────


def _prune_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = _fake_home(tmp_path, monkeypatch)
    # stamped CLI-minted copies across the flat table surfaces
    _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
    _seed_stamped_skill(home, ".pi/agent/skills/vesma-recall/SKILL.md")
    _seed_stamped_skill(home, ".copilot/skills/vesma-search/SKILL.md")
    _seed_stamped_skill(home, ".zcode/skills/vesma-search/SKILL.md")
    # foreign and unstamped stay
    (home / ".agents" / "skills" / "user-notes.md").write_text("notes\n", encoding="utf-8")
    unstamped = home / ".pi" / "agent" / "skills" / "vesma-handmade"
    unstamped.mkdir(parents=True)
    (unstamped / "SKILL.md").write_text("# handmade, no stamp\n", encoding="utf-8")
    return home


class TestPruneVerb:
    def test_requires_home_or_all_homes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_home(tmp_path, monkeypatch)
        result = runner.invoke(app, ["integration", "prune"])
        assert result.exit_code == 1
        assert "--home" in _flat(result)

    def test_prune_home_moves_all_surfaces_only_stamped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _prune_home(tmp_path, monkeypatch)
        result = runner.invoke(app, ["integration", "prune", "--home", str(home)])
        assert result.exit_code == 0, result.output
        assert not (home / ".agents" / "skills" / "vesma-recall").exists()
        assert not (home / ".pi" / "agent" / "skills" / "vesma-recall").exists()
        assert not (home / ".copilot" / "skills" / "vesma-search").exists()
        assert not (home / ".zcode" / "skills" / "vesma-search").exists()
        assert (home / ".agents" / "skills" / "user-notes.md").read_text() == "notes\n"
        assert (home / ".pi" / "agent" / "skills" / "vesma-handmade" / "SKILL.md").is_file()
        backups = list((home / ".local" / "share" / "vesma" / "backups").glob("skills-prune-*"))
        assert len(backups) == 1, "one timestamped backup root per run"
        moved = {p.name for p in backups[0].iterdir()}
        assert {"vesma-recall", "vesma-search"} <= moved

    def test_prune_dry_run_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _prune_home(tmp_path, monkeypatch)
        before = _home_tree(home)
        result = runner.invoke(app, ["integration", "prune", "--home", str(home), "--dry-run"])
        assert result.exit_code == 0, result.output
        assert _home_tree(home) == before
        assert not (home / ".local" / "share" / "vesma" / "backups").exists()

    def test_prune_idempotent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = _prune_home(tmp_path, monkeypatch)
        first = runner.invoke(app, ["integration", "prune", "--home", str(home)])
        assert first.exit_code == 0, first.output
        second = runner.invoke(app, ["integration", "prune", "--home", str(home)])
        assert second.exit_code == 0, second.output
        assert "Nothing to prune" in _flat(second)
        assert (
            len(list((home / ".local" / "share" / "vesma" / "backups").glob("skills-prune-*"))) == 1
        ), "the empty second run creates no fresh backup shell"

    def test_prune_all_homes_defaults_to_dry_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        sibling = home / ".distrobox" / "box-b" / "home"
        _seed_stamped_skill(sibling, ".agents/skills/vesma-recall/SKILL.md")
        _seed_stamped_skill(home, ".agents/skills/vesma-search/SKILL.md")
        before = _home_tree(tmp_path)
        result = runner.invoke(app, ["integration", "prune", "--all-homes"])
        assert result.exit_code == 0, result.output
        assert _home_tree(tmp_path) == before, "--all-homes without --yes never writes"
        assert "dry-run" in _flat(result).lower()

    def test_prune_all_homes_yes_applies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        sibling = home / ".distrobox" / "box-b" / "home"
        _seed_stamped_skill(sibling, ".agents/skills/vesma-recall/SKILL.md")
        result = runner.invoke(app, ["integration", "prune", "--all-homes", "--yes"])
        assert result.exit_code == 0, result.output
        assert not (sibling / ".agents" / "skills" / "vesma-recall").exists()

    def test_prune_symlink_guard_not_weakened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        skills = home / ".agents" / "skills"
        skills.mkdir(parents=True)
        outside = tmp_path / "elsewhere"
        stamped = outside / "SKILL.md"
        stamped.parent.mkdir(parents=True)
        stamped.write_text(stamp_content("# outside\n", STALE), encoding="utf-8")
        entry = skills / "vesma-shadow"
        entry.mkdir()
        (entry / "SKILL.md").write_text("# inside, unstamped\n", encoding="utf-8")
        (entry / "link").symlink_to(outside, target_is_directory=True)
        result = runner.invoke(app, ["integration", "prune", "--home", str(home)])
        assert result.exit_code == 0, result.output
        assert entry.exists() and (entry / "link").is_symlink(), "dir-symlink entry never moves"

    def test_flat_skill_surfaces_table_derived(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        cfg = load_targets(home=home)
        paths = {str(p) for _, p in flat_skill_surfaces(home, cfg)}
        assert str(home / ".agents" / "skills") in paths
        assert str(home / ".pi" / "agent" / "skills") in paths
        assert str(home / ".zcode" / "skills") in paths
        # legacy copilot skills surface (retired deploy, amendment A2) rides the table
        assert str(home / ".copilot" / "skills") in paths

    def test_setup_prune_duplicates_alias_covers_the_whole_table(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """setup --prune-duplicates stays an alias of the prune mover — now
        over the whole flat-surface table."""
        home = _fake_home(tmp_path, monkeypatch)
        _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
        _seed_stamped_skill(home, ".pi/agent/skills/vesma-recall/SKILL.md")
        result = runner.invoke(app, ["integration", "setup", "--prune-duplicates"])
        assert result.exit_code == 0, result.output
        assert "Pruned 2 duplicate(s)" in _flat(result)
        assert not (home / ".pi" / "agent" / "skills" / "vesma-recall").exists()


# ── E: doctor honesty (§3.E.1-E.2) ───────────────────────────────────────────


class TestDoctorPrescriptions:
    def test_flat_skills_note_cross_home_names_home_and_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.cli.doctor import _check_mcp_server

        served = _fake_home(tmp_path, monkeypatch, name="host-home")
        (served / ".zcode").mkdir()
        (served / ".agents").mkdir()
        carrier_home = served / ".distrobox" / "box-b" / "home"
        _manifest(
            carrier_home
            / ".zcode"
            / "cli"
            / "plugins"
            / "cache"
            / "agent-plugins"
            / "vesma"
            / STALE,
            STALE,
            position=".zcode-plugin",
            skills=True,
        )
        _seed_stamped_skill(served, ".zcode/skills/vesma-recall/SKILL.md")
        detail = _check_mcp_server().detail
        assert "zcode: 1 stamped flat skill(s)" in detail
        assert str(carrier_home) in detail, "the note must name the carrier's home"
        assert "--target zcode" in detail, "prescription names the target (bare may hit the gate)"

    def test_flat_skills_note_same_home_keeps_legacy_wording(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.cli.doctor import _check_mcp_server

        served = _fake_home(tmp_path, monkeypatch, name="host-home")
        (served / ".zcode").mkdir()
        _manifest(
            served / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma" / "6.21.0",
            "6.21.0",
            position=".zcode-plugin",
        )
        _seed_stamped_skill(served, ".zcode/skills/vesma-recall/SKILL.md")
        detail = _check_mcp_server().detail
        assert "consider `vesma integration update` reconciliation" in detail
        assert "--home" not in detail

    def test_mcp_reconciliation_line_names_cross_home_carrier(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.cli.doctor import _check_mcp_server

        served = _fake_home(tmp_path, monkeypatch, name="host-home")
        sibling = served / ".distrobox" / "box-b" / "home"
        _manifest(sibling / ".vscode" / "agent-plugins" / "vesma", STALE)
        copilot_cfg = served / ".copilot" / "mcp-config.json"
        copilot_cfg.parent.mkdir(parents=True)
        copilot_cfg.write_text(
            json.dumps({"mcpServers": {"vesma": {"command": "vesma"}}}), encoding="utf-8"
        )
        detail = _check_mcp_server().detail
        assert "copilot: plugin carrier detected" in detail
        assert str(sibling) in detail
        tail = [ln for ln in detail.split("; ") if "both plugin carrier" in ln]
        assert tail and str(sibling) in tail[0], "the reconciliation tail carries the home"

    def test_him_freshness_stale_row_names_carrier_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.cli.doctor import _check_him_surfaces

        served = _fake_home(tmp_path, monkeypatch, name="host-home")
        pack = tmp_path / "integrations"
        pack.mkdir()
        (pack / "him.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "revision": "2026-12-18",
                    "harnesses": {
                        "zcode-cli": {
                            "surfaces": [
                                {
                                    "kind": "mcp",
                                    "path": "~/.zcode/cli/config.json",
                                    "scope": "user",
                                    "state_class": "vendor_state",
                                    "mutability": "read_only",
                                    "ownership": {"managed_by": "plugin"},
                                    "discovery": [
                                        {"reader_face": "zcode-cli", "owner_face": "plugin-sync"}
                                    ],
                                }
                            ]
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (served / ".zcode" / "cli").mkdir(parents=True)
        (served / ".zcode" / "cli" / "config.json").write_text("{}", encoding="utf-8")
        carrier_home = served / ".distrobox" / "box-b" / "home"
        _manifest(
            carrier_home
            / ".zcode"
            / "cli"
            / "plugins"
            / "cache"
            / "agent-plugins"
            / "vesma"
            / "6.0.0",
            "6.0.0",
            position=".zcode-plugin",
        )
        result = _check_him_surfaces(home=served, matrix_root=pack)
        assert "carrier-owned stale" in result.detail
        assert str(carrier_home) in result.detail, "E.2: the redirect row names the home"


# ── Collisions: private canonical over shared-generic (owner word 23.12) ─────


def _zcode_carrier_with_payload(home: Path, *skill_names: str, version: str = STALE) -> Path:
    payload = home / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma" / version
    _manifest(payload, version, position=".zcode-plugin", skills=True)
    for name in skill_names:
        (payload / "skills" / name).mkdir(parents=True)
        (payload / "skills" / name / "SKILL.md").write_text("# carrier copy\n", encoding="utf-8")
    return payload


class TestSurfaceCollisions:
    def test_carrier_plus_stamped_generic_same_name_is_a_collision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """(a) private wins: the same name on the proven carrier layer AND
        a stamped generic copy is a defect — detect/doctor SAY it and
        prescribe PRUNE (never update for this class)."""
        from vesma.cli.integration import surface_collisions

        home = _fake_home(tmp_path, monkeypatch)
        _zcode_carrier_with_payload(home, "vesma-recall", "vesma-bootstrap")
        _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
        collisions = surface_collisions(home)
        assert collisions
        c = next(x for x in collisions if str(x.surface).endswith(".agents/skills"))
        assert c.face == "zcode-cache"
        assert "vesma-recall" in c.names

    def test_detect_prints_collision_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _zcode_carrier_with_payload(home, "vesma-recall")
        _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
        result = runner.invoke(app, ["integration", "detect", "--home", str(home)])
        assert result.exit_code == 0, result.output
        out = _flat(result)
        assert "collision" in out
        assert "private wins; generic copy shadows/masks — prune candidate" in out
        assert "vesma integration prune" in out
        assert "vesma-recall" in _nows(result), "name survives terminal wrap"

    def test_doctor_integration_collision_prescribes_prune(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.cli.doctor import _check_integration

        home = _fake_home(tmp_path, monkeypatch)
        (home / ".zcode").mkdir()
        _zcode_carrier_with_payload(home, "vesma-recall")
        _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
        result = _check_integration()
        assert "COLLISION" in result.detail
        assert "vesma integration prune" in result.detail
        # the collision sentence must NOT route this class through update
        collision_part = result.detail[result.detail.index("COLLISION") :]
        assert "run `vesma integration update`" not in collision_part

    def test_no_carrier_generic_is_legitimate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """(b) with NO carrier the generic layer is the owning surface —
        legitimate state, never a collision, never prune-worded as a defect."""
        from vesma.cli.integration import surface_collisions

        home = _fake_home(tmp_path, monkeypatch)
        _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
        assert surface_collisions(home) == []
        result = runner.invoke(app, ["integration", "detect", "--home", str(home)])
        # no collision ROW may appear (the header's scope note names the
        # class, so the discriminant is the row wording, not the keyword)
        rendered = "".join(result.output.split())
        assert "collisionsurface=" not in rendered
        assert "private wins; generic copy" not in _flat(result)

    def test_unstamped_generic_name_overlap_is_not_a_collision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unstamped ``vesma-*`` dir of the same name is user property —
        not provably the CLI-minted generic layer; the shadow claim needs
        the stamp (same discipline as the prune mover)."""
        from vesma.cli.integration import surface_collisions

        home = _fake_home(tmp_path, monkeypatch)
        _zcode_carrier_with_payload(home, "vesma-recall")
        user = home / ".agents" / "skills" / "vesma-recall"
        user.mkdir(parents=True)
        (user / "SKILL.md").write_text("# mine\n", encoding="utf-8")
        assert surface_collisions(home) == []

    def test_update_dry_run_does_not_touch_generic(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """(a, tail) the collision class is not solved by update: a dry-run
        update leaves the generic stamped copy exactly where it is."""
        home = _fake_home(tmp_path, monkeypatch)
        _zcode_carrier_with_payload(home, "vesma-recall")
        dest = _seed_stamped_skill(home, ".agents/skills/vesma-recall/SKILL.md")
        result = runner.invoke(
            app, ["integration", "update", "--home", str(home), "--target", "agents", "--dry-run"]
        )
        assert result.exit_code in (0, 3), result.output  # skip/redirect verdict, not a crash
        assert dest.is_file(), "dry-run never removes or refreshes the generic copy"

    def test_collision_table_matches_healer_ownership(self) -> None:
        """The ownership table is ONE canon: the collision map must stay
        byte-equal to the healer's HEALABLE_SURFACES rows (drift between
        the two is a silent loss of the doctrine)."""
        from vesma.cli.healer import HEALABLE_SURFACES
        from vesma.cli.integration import COLLISION_SURFACES

        assert {k: frozenset(v) for k, v in HEALABLE_SURFACES.items()} == COLLISION_SURFACES


# ── PluginCarrier provenance field contract ─────────────────────────────────


class TestCarrierProvenance:
    def test_positional_construction_stays_compatible(self) -> None:
        c = PluginCarrier(Path("/r"), "1.0")
        assert c.payload is None and c.manifest_position is None

    def test_zcode_cache_flat_position_provenance(self, tmp_path: Path) -> None:
        vesma = tmp_path / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma"
        _manifest(vesma, "6.23.6", position=".zcode-plugin")
        found = find_zcode_plugin_carrier(tmp_path)
        assert found is not None and found.manifest_position == ".zcode-plugin"


# ── Review stack: uniform uid-guard, registry hardening, markup-safe rows ─────


class TestReviewFollowups:
    def test_primary_glob_siblings_are_uid_guarded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """S-P2 (card c5754131): the guard is UNIFORM — a sibling found via
        the primary home's own distrobox glob is auto-discovered too, so a
        foreign-uid directory never joins the probe list."""
        import vesma.cli.integration as integ

        primary = tmp_path / "host-home"
        ok = primary / ".distrobox" / "good" / "home"
        foreign = primary / ".distrobox" / "bad" / "home"
        ok.mkdir(parents=True)
        foreign.mkdir(parents=True)
        real = os.getuid()

        def fake_stat_uid(path: Path) -> int | None:
            p = Path(path)
            if p == foreign:
                return real + 999
            return real if p.exists() else None

        monkeypatch.setattr(integ, "_stat_uid", fake_stat_uid)
        homes = known_homes(primary)
        assert ok in homes
        assert foreign not in homes, "unguarded primary-glob siblings were the spot-check finding"

    def test_home_level_symlink_to_foreign_uid_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """S-P2 symlink pin: the home entry of a sibling is a SYMLINK whose
        target (after following) belongs to another uid → the candidate is
        skipped by the probe guard. (The prune mover keeps its own separate
        entry-level symlink discipline — untouched here.)"""
        import vesma.cli.integration as integ

        primary = tmp_path / "host-home"
        target = tmp_path / "foreign-home"
        target.mkdir()
        box = primary / ".distrobox" / "box"
        box.mkdir(parents=True)
        (box / "home").symlink_to(target)
        real = os.getuid()

        def fake_stat_uid(path: Path) -> int | None:
            p = Path(path)
            # stat follows symlinks: querying the linked home answers with
            # the TARGET's foreign ownership (real-uid would be real+4242)
            if p == target or p == box / "home":
                return real + 4242
            return real if p.exists() else None

        monkeypatch.setattr(integ, "_stat_uid", fake_stat_uid)
        assert known_homes(primary) == [primary]

    def test_registry_same_face_max_version_wins(self, tmp_path: Path) -> None:
        """P3-5: several vesma rows for ONE face (re-install history) must
        collapse to the MAX dotted-numeric version — never last-wins. The
        rows are ordered high-then-low so last-wins would pick the LOW one."""
        root = tmp_path / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma"
        high = root / "6.2.0"
        low = root / "6.1.0"
        high.mkdir(parents=True)
        low.mkdir(parents=True)
        _installed_plugins(
            tmp_path, [_vesma_registry_row(high, "6.2.0"), _vesma_registry_row(low, "6.1.0")]
        )
        claims = registry_claims(tmp_path)
        assert [c.face for c in claims] == ["zcode-cache"], "one claim per face"
        assert claims[0].version == "6.2.0"
        assert claims[0].install_path == high

    def test_registry_size_cap_skips_oversize(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """S-P3a: an oversized registry file is skipped BEFORE parsing
        (advisory data must not turn the probe into an unbounded read).
        The cap is shrunk via the module constant — the behavior pinned is
        the size gate itself."""
        import vesma.cli.integration as integ

        monkeypatch.setattr(integ, "REGISTRY_MAX_BYTES", 64)
        install = tmp_path / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma"
        install.mkdir(parents=True)
        f = _installed_plugins(tmp_path, [_vesma_registry_row(install)])
        assert f.stat().st_size > 64
        assert registry_claims(tmp_path) == []
        # and the same file parses once it fits the cap
        monkeypatch.setattr(integ, "REGISTRY_MAX_BYTES", 1 << 20)
        assert [c.face for c in registry_claims(tmp_path)] == ["zcode-cache"]

    def test_detect_prints_bracketed_fs_names_intact(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """S-P3b: an FS name containing rich-markup shapes (``[next]``) must
        survive the detect rows verbatim — before the fix the markup parser
        SILENTLY DROPPED the bracketed segment."""
        home = _fake_home(tmp_path, monkeypatch)
        unknown = home / ".vscode" / "agent-plugins" / "hub-[next]-vesma"
        _manifest(unknown / "zz", "7.0.0", position=".plugin")
        result = runner.invoke(app, ["integration", "detect", "--home", str(home)])
        assert result.exit_code == 0, result.output
        rendered = _nows(result).replace("\\", "")  # escape backslashes, keep the name
        assert "hub-[next]-vesma" in rendered
