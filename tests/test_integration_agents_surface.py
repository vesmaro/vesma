"""Plugin agents surface probe (doctor/detect; owner word 2026-12-24).

The incident class this pins: the harness failed to attach the plugin's
MCP server and silently DROPPED the pack's plugin-carried subagents
(their ``tools:`` lists reference only ``mcp__plugin_*`` names), while
the skills stayed visible — invisible to every doctor check until a
session actually tried to spawn an agent. Five row classes, each with
its honest status:

* STATIC BINDING — carrier found, payload ``agents/`` non-empty, the
  manifest declares ``agents`` (a missing declaration alone is never a
  defect — the bundle proof stays the layout fact);
* PROFILE RESOLVABILITY — every payload agent's plugin-form tools
  reference a server the plugin's OWN ``mcp.json`` declares;
* DYNAMIC PLANE — a read-only GET reproducing the connector shim's
  probe logic (the shim is never executed; alive = ``200/401/403``);
* FLAT-FALLBACK STATE — the payload-conditional pin (6.24.0): bundle →
  flat stamped copies are DUPLICATE; no bundle → the flat layer is
  REQUIRED, its absence is the MISSING fallback FAIL;
* HONEST HEAL BOUNDARY — only the FILE leg is healable by this product;
  a down plane is a service/session matter (the prescription line never
  names a config edit).

No test here touches the network: the plane probes run against a
monkeypatched ``urllib.request.urlopen``, and the state layouts install
carriers without a connector shim (probe skipped by design).
"""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from vesma.cli.doctor import _check_plugin_agents
from vesma.cli.integration import (
    AGENTS_CARRIER_FACES,
    CARRIER_EXTRA_HOMES_ENV,
    HOUSE_TOKEN_SECRET_ENV,
    AgentsSurfaceState,
    PlaneState,
    PluginCarrier,
    agent_profile,
    agents_surface_report,
    carrier_declares_agents,
    carrier_mcp_server_names,
    probe_injector_plane,
    stamp_content,
)
from vesma.cli.main import app

runner = CliRunner()

RELEASE = "9.9.9"  # the manager's own version in the fake-pack tests
STALE = "5.9.9"  # a same-line carrier version, older than RELEASE

CURATOR_MD = "vesma-curator.md"
PROCESSOR_MD = "vesma-processor.md"


@pytest.fixture(autouse=True)
def _no_operator_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probes must never inherit the machine's real extra-homes config or
    a real house-token path — every layout stays inside the fake tree."""
    monkeypatch.delenv(CARRIER_EXTRA_HOMES_ENV, raising=False)
    monkeypatch.delenv(HOUSE_TOKEN_SECRET_ENV, raising=False)


def _fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "fake-home") -> Path:
    home = tmp_path / name
    (home / ".zcode" / "cli").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


def _agent_md(name: str, tools_lines: list[str]) -> str:
    """One payload agent body: frontmatter name + an optional tools list."""
    head = f"---\nname: {name}\ndescription: agent\n"
    if tools_lines:
        head += "tools:\n" + "".join(f"  - {tool}\n" for tool in tools_lines)
    return head + "---\n# body\n"


def _install_zcode_carrier(
    home: Path,
    version: str = RELEASE,
    *,
    agents: bool = True,
    mcp: bool = False,
    agent_bodies: dict[str, str] | None = None,
    declares_agents: bool = True,
) -> Path:
    """The zcode cache layout with a REALISTIC manifest: userConfig
    (vesmaUrl default), mcpServers (server ``vesma``), the ``agents``
    declaration, mcp.json, an optional connector shim and skills payload.

    ``mcp=False`` ships no shim — the plane probe is skipped by design and
    no test below touches the network through the state layouts.
    """
    payload = home / ".zcode" / "cli" / "plugins" / "cache" / "agent-plugins" / "vesma" / version
    manifest: dict[str, Any] = {"name": "vesma", "version": version}
    if declares_agents:
        manifest["agents"] = "./agents"
    manifest["skills"] = "./skills"
    manifest["userConfig"] = {
        "vesmaUrl": {
            "type": "string",
            "default": "http://127.0.0.1:8789/mcp/",
            "required": True,
        }
    }
    manifest["mcpServers"] = {"vesma": {"type": "stdio"}}
    nested = payload / ".zcode-plugin"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    if mcp:
        (payload / "mcp.json").write_text(
            json.dumps({"mcpServers": {"vesma": {"type": "stdio"}}}),
            encoding="utf-8",
        )
        shim = payload / "mcp"
        shim.mkdir(parents=True, exist_ok=True)
        (shim / "vesma-connector.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    skills = payload / "skills" / "vesma-search"
    skills.mkdir(parents=True, exist_ok=True)
    (skills / "SKILL.md").write_text("# carrier copy\n", encoding="utf-8")
    if agents:
        agents_dir = payload / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        bodies = agent_bodies or {
            CURATOR_MD: _agent_md(
                "vesma-curator",
                [
                    "mcp__plugin_vesma_vesma__vesma_search",
                    "mcp__plugin_vesma_vesma__vesma_add",
                ],
            ),
            PROCESSOR_MD: _agent_md(
                "vesma-processor",
                [
                    "mcp__plugin_vesma_vesma__vesma_stats",
                ],
            ),
        }
        for filename, body in bodies.items():
            (agents_dir / filename).write_text(body, encoding="utf-8")
    return payload


def _seed_stamped_agent(home: Path, name: str = CURATOR_MD, *, version: str = STALE) -> Path:
    """A stamped flat agent copy the way a previous CLI release minted it."""
    dest = home / ".zcode" / "agents" / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    stem = dest.stem
    dest.write_text(stamp_content(f"---\nname: {stem}\n---\n# seeded\n", version), "utf-8")
    return dest


def _zcode_row(home: Path) -> Any:
    rows = agents_surface_report(home)
    assert rows, "the owning face is always reported"
    return next(row for row in rows if row.face == "zcode-cache")


# ── 1. Static binding ─────────────────────────────────────────────────────────


class TestStaticBinding:
    def test_bundle_with_declaration_is_the_target_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True)
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.BUNDLED
        assert row.declares_agents is True
        assert row.carrier is not None and row.carrier.version == RELEASE
        assert row.unresolvable == 0

    def test_missing_bundle_is_not_a_defect_by_itself(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Class-1 honesty: a carrier without the agents payload reads
        fallback (flat deployed) — never a FAIL on the bundle alone."""
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=False)
        _seed_stamped_agent(home)
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.FALLBACK
        assert row.declares_agents is True  # declaration ≠ bundle proof

    def test_no_carrier_no_flat_dir_is_absent_skip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.ABSENT
        assert row.carrier is None

    def test_manifest_declaration_gone_reads_honestly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True, declares_agents=False)
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.BUNDLED, (
            "the bundle proof is the layout fact, not the manifest claim"
        )
        assert row.declares_agents is False


# ── 2. Profile resolvability ──────────────────────────────────────────────────


class TestProfileResolvability:
    def test_plugin_form_resolves_against_plugin_own_mcp_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True)
        row = _zcode_row(home)
        assert row.unresolvable == 0
        assert [p.name for p in row.profiles] == ["vesma-curator", "vesma-processor"]

    def test_unknown_server_is_unresolvable_with_agent_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The P2 class: the profile references a server the plugin's own
        mcp.json does not declare — the row names agent + missing server."""
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(
            home,
            agent_bodies={
                CURATOR_MD: _agent_md(
                    "vesma-curator",
                    [
                        "mcp__plugin_vesma_billing__vesma_add",
                    ],
                ),
                PROCESSOR_MD: _agent_md(
                    "vesma-processor",
                    [
                        "mcp__plugin_vesma_vesma__vesma_stats",
                    ],
                ),
            },
        )
        row = _zcode_row(home)
        assert row.unresolvable == 1
        bad = row.profiles[0]
        assert bad.name == "vesma-curator"
        assert bad.missing_servers == ("billing",)

    def test_bare_tool_form_is_unresolvable_under_a_plugin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A payload shipping the bare ``mcp__vesma__`` spelling is a hub
        packaging bug (the harness refuses the spawn outright)."""
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(
            home,
            agent_bodies={
                CURATOR_MD: _agent_md("vesma-curator", ["mcp__vesma__vesma_search"]),
                PROCESSOR_MD: _agent_md(
                    "vesma-processor",
                    [
                        "mcp__plugin_vesma_vesma__vesma_stats",
                    ],
                ),
            },
        )
        row = _zcode_row(home)
        assert row.unresolvable == 1
        bad = row.profiles[0]
        assert bad.bare_tools == ("mcp__vesma__vesma_search",)
        assert bad.missing_servers == ("vesma",)

    def test_corrupt_frontmatter_is_a_row_not_a_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(
            home,
            agent_bodies={
                CURATOR_MD: "# no frontmatter at all\n",
                PROCESSOR_MD: _agent_md(
                    "vesma-processor",
                    [
                        "mcp__plugin_vesma_vesma__vesma_stats",
                    ],
                ),
            },
        )
        row = _zcode_row(home)
        assert row.unresolvable == 1
        assert "frontmatter" in row.profiles[0].parse_error

    def test_unreadable_manifest_extreme_reads_unresolvable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A carrier whose manifest is unreadable declares no servers, so
        every plugin-form tool it ships reads unresolvable (fail-closed
        honesty, never a manufactured «ok»)."""
        home = _fake_home(tmp_path, monkeypatch)
        payload = _install_zcode_carrier(home, agents=True)
        (payload / ".zcode-plugin" / "plugin.json").write_text("{broken", encoding="utf-8")
        row = _zcode_row(home)
        assert row.unresolvable == len(row.profiles)
        assert row.unresolvable > 0

    def test_mcp_json_is_the_primary_server_source(self, tmp_path: Path) -> None:
        payload = tmp_path / "vesma" / RELEASE
        nested = payload / ".zcode-plugin"
        nested.mkdir(parents=True)
        (nested / "plugin.json").write_text(
            json.dumps({"name": "vesma", "version": RELEASE}),
            encoding="utf-8",
        )
        assert (
            carrier_mcp_server_names(
                PluginCarrier(root=payload.parent, version=RELEASE, payload=payload)
            )
            == ()
        ), "no mcp.json, no manifest mcpServers — no declared servers"

    def test_agent_profile_helper_pins_the_server_split(self, tmp_path: Path) -> None:
        path = tmp_path / CURATOR_MD
        path.write_text(
            _agent_md(
                "vesma-curator",
                [
                    "mcp__plugin_vesma_vesma__vesma_search",
                    "mcp__plugin_other_vesma__vesma_add",
                ],
            ),
            encoding="utf-8",
        )
        profile = agent_profile(path, plugin_name="vesma", declared_servers=frozenset({"vesma"}))
        assert profile.resolvable is False
        assert profile.missing_servers == ("other_vesma",)


# ── 3. Dynamic plane (monkeypatched urllib — no real network) ─────────────────


class _FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestPlaneProbe:
    @pytest.fixture
    def secret(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "house.secret"
        path.write_text("house-token-value\n", encoding="utf-8")
        monkeypatch.setenv(HOUSE_TOKEN_SECRET_ENV, str(path))
        return path

    def test_alive_200_carries_code_and_latency(
        self,
        monkeypatch: pytest.MonkeyPatch,
        secret: Path,
    ) -> None:
        seen: list[Any] = []

        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            seen.append((request, timeout))
            return _FakeResponse(200)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        probe = probe_injector_plane("http://127.0.0.1:8789/mcp/")
        assert probe.state is PlaneState.ALIVE
        assert probe.code == 200
        request, timeout = seen[0]
        assert timeout == pytest.approx(3.0)
        assert request.get_header("Authorization") == "Bearer house-token-value"
        assert request.get_header("Accept") == "*/*", "the shim's curl sends it; the probe must too"

    def test_auth_rejections_still_prove_the_plane_alive(
        self, monkeypatch: pytest.MonkeyPatch, secret: Path
    ) -> None:
        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            raise urllib.error.HTTPError(request.full_url, 403, "forbidden", None, None)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        probe = probe_injector_plane("http://localhost:8789/mcp/")
        assert probe.state is PlaneState.ALIVE
        assert probe.code == 403

    def test_timeout_reads_unreachable_code_zero(
        self, monkeypatch: pytest.MonkeyPatch, secret: Path
    ) -> None:
        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            raise urllib.error.URLError("timed out")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        probe = probe_injector_plane("http://127.0.0.1:8789/mcp/")
        assert probe.state is PlaneState.UNREACHABLE
        assert probe.code == 0

    def test_server_error_is_not_alive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            raise urllib.error.HTTPError(request.full_url, 503, "nope", None, None)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        probe = probe_injector_plane(
            "http://127.0.0.1:8789/mcp/", token_path=tmp_path / "absent.secret"
        )
        assert probe.state is PlaneState.UNREACHABLE
        assert probe.code == 503

    def test_token_never_travels_to_a_non_loopback_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        secret: Path,
    ) -> None:
        """The shim's C2 loopback guard, reproduced: a non-loopback probe
        URL never receives the house token."""
        seen: list[Any] = []

        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            seen.append(request)
            return _FakeResponse(200)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        probe = probe_injector_plane("http://example.invalid:8789/mcp/")
        assert probe.state is PlaneState.ALIVE
        assert seen[0].get_header("Authorization") is None

    def test_absent_secret_falls_back_to_unauthenticated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(HOUSE_TOKEN_SECRET_ENV, str(tmp_path / "absent.secret"))
        seen: list[Any] = []

        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            seen.append(request)
            return _FakeResponse(401)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        probe = probe_injector_plane("http://127.0.0.1:8789/mcp/")
        assert probe.state is PlaneState.ALIVE
        assert seen[0].get_header("Authorization") is None

    def test_non_http_scheme_is_not_probed(self) -> None:
        assert probe_injector_plane("ftp://127.0.0.1:8789/mcp/").state is PlaneState.NOT_PROBED
        assert probe_injector_plane("not a url").state is PlaneState.NOT_PROBED

    def test_carrier_without_shim_is_not_probed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True, mcp=False)
        row = _zcode_row(home)
        assert row.plane.state is PlaneState.NOT_PROBED


# ── 4. Flat-fallback state (the L-layouts) ────────────────────────────────────


class TestFlatFallbackState:
    def test_l1_bundle_plus_flat_stamped_is_duplicate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True, mcp=False)
        _seed_stamped_agent(home)
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.DUPLICATE
        assert CURATOR_MD in row.flat_stamped
        assert "prune" in row.recipe

    def test_l2_clean_bundle_passes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True, mcp=False)
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.BUNDLED
        assert row.flat_stamped == ()

    def test_l3_fallback_in_place_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=False, mcp=False)
        _seed_stamped_agent(home)
        _seed_stamped_agent(home, PROCESSOR_MD)
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.FALLBACK
        assert set(row.flat_stamped) == {CURATOR_MD, PROCESSOR_MD}

    def test_l4_missing_fallback_is_the_fail_class(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No bundle AND no flat layer: this machine has no working agents
        channel at all — the FAIL class with the update recipe."""
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=False, mcp=False)
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.MISSING
        assert "--target zcode" in row.recipe

    def test_l4_no_carrier_missing_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The incident shape on the OWNING face: the plugin vanished but
        the harness remains — the flat fallback is REQUIRED and absent."""
        home = _fake_home(tmp_path, monkeypatch)
        (home / ".zcode" / "agents").mkdir(parents=True)  # empty flat dir
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.MISSING

    def test_unstamped_names_never_count_as_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=False, mcp=False)
        dest = home / ".zcode" / "agents" / CURATOR_MD
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("---\nname: vesma-curator\n---\n# user's own\n", encoding="utf-8")
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.MISSING, (
            "an unstamped vesma-* name is user property — never the fallback proof"
        )

    def test_non_owning_face_without_bundle_is_absent_never_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Hub-store faces carry no fallback contract — a pre-fix carrier
        there reads absent (SKIP), never the FAIL class."""
        home = _fake_home(tmp_path, monkeypatch)
        store = (
            home
            / ".vscode"
            / "agent-plugins"
            / "file-vscode-agent-plugins-vesma-zcode"
            / "1a27f600307"
        )
        nested = store / ".zcode-plugin"
        nested.mkdir(parents=True)
        (nested / "plugin.json").write_text(
            json.dumps({"name": "vesma", "version": RELEASE}),
            encoding="utf-8",
        )
        rows = agents_surface_report(home)
        vscode = next(row for row in rows if row.face == "vscode")
        assert vscode.state is AgentsSurfaceState.ABSENT

    def test_owning_face_is_always_reported_even_without_a_sighting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        faces = {row.face for row in agents_surface_report(home)}
        assert faces >= AGENTS_CARRIER_FACES


# ── 5. Doctor + detect rendering, heal boundary, secrets ─────────────────────


def _flat(result: object) -> str:
    return " ".join(str(getattr(result, "output", result)).split())


class TestDoctorAndDetectPrint:
    def test_doctor_pass_shape_on_the_clean_bundle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True, mcp=False)
        result = _check_plugin_agents()
        assert result.status.value == "pass"
        assert "agents=bundled" in result.detail
        assert "profiles=2/2 resolvable" in result.detail

    def test_doctor_fails_on_missing_fallback_with_recipe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=False, mcp=False)
        result = _check_plugin_agents()
        assert result.status.value == "fail"
        assert "agents=missing" in result.detail
        assert "--target zcode" in result.detail

    def test_doctor_warns_on_duplicate_with_prune_recipe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True, mcp=False)
        _seed_stamped_agent(home)
        result = _check_plugin_agents()
        assert result.status.value == "warn"
        assert "agents=duplicate" in result.detail
        assert "prune" in result.detail

    def test_doctor_names_unresolvable_profile_agent_and_server(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(
            home,
            agent_bodies={
                CURATOR_MD: _agent_md(
                    "vesma-curator",
                    [
                        "mcp__plugin_vesma_billing__vesma_add",
                    ],
                ),
                PROCESSOR_MD: _agent_md(
                    "vesma-processor",
                    [
                        "mcp__plugin_vesma_vesma__vesma_stats",
                    ],
                ),
            },
        )
        result = _check_plugin_agents()
        assert result.status.value == "warn"
        assert "vesma-curator" in result.detail
        assert "billing" in result.detail

    def test_doctor_plane_down_is_fail_with_service_prescription(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True, mcp=True)
        monkeypatch.setenv(HOUSE_TOKEN_SECRET_ENV, str(home / "absent.secret"))

        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            raise urllib.error.URLError("connection refused")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        result = _check_plugin_agents()
        assert result.status.value == "fail"
        assert "plane NOT answering" in result.detail
        assert "vesma service status" in result.detail
        assert "will NOT help" in result.detail

    def test_doctor_heal_boundary_never_names_config_edits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Class-5 pin: even on the FAIL shapes the prescriptions stay on
        the file leg (update/prune) and the service status line — the
        doctor never prescribes writing harness configs."""
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=False, mcp=False)
        result = _check_plugin_agents()
        assert result.status.value == "fail"
        assert "mcp-config" not in result.detail
        assert "config.json" not in result.detail

    def test_detect_prints_machine_readable_agents_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True, mcp=False)
        result = runner.invoke(app, ["integration", "detect", "--home", str(home)])
        assert result.exit_code == 0, result.output
        out = _flat(result)
        assert "face=zcode-cache agents=bundled" in out
        assert "profiles=ok" in out
        assert "plane=not-probed" in out

    def test_detect_survives_rich_on_unresolvable_listing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The M-slice lesson (rich swallows bracketed tokens): the row
        tokens must survive console rendering verbatim."""
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(
            home,
            agent_bodies={
                CURATOR_MD: _agent_md(
                    "vesma-curator",
                    [
                        "mcp__plugin_vesma_billing__vesma_add",
                    ],
                ),
                PROCESSOR_MD: _agent_md(
                    "vesma-processor",
                    [
                        "mcp__plugin_vesma_vesma__vesma_stats",
                    ],
                ),
            },
        )
        result = runner.invoke(app, ["integration", "detect", "--home", str(home)])
        assert result.exit_code == 0, result.output
        out = _flat(result)
        assert "profiles=1-unresolvable" in out
        assert "vesma-curator" in out
        assert "billing" in out

    def test_token_value_never_reaches_a_report(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret = home_secret = tmp_path / "house.secret"
        home_secret.write_text("house-token-value\n", encoding="utf-8")
        home = _fake_home(tmp_path, monkeypatch)
        _install_zcode_carrier(home, agents=True, mcp=True)
        monkeypatch.setenv(HOUSE_TOKEN_SECRET_ENV, str(secret))

        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            return _FakeResponse(200)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        doctor_result = _check_plugin_agents()
        cli_result = runner.invoke(app, ["integration", "detect", "--home", str(home)])
        for rendered in (doctor_result.detail, cli_result.output):
            assert "house-token-value" not in rendered
            assert "Bearer" not in rendered


# ── 6. Fail-soft discipline ───────────────────────────────────────────────────


class TestFailSoft:
    def test_declares_agents_is_false_for_a_hollow_carrier(self, tmp_path: Path) -> None:
        carrier = PluginCarrier(root=tmp_path / "nope", version=None)
        assert carrier_declares_agents(carrier) is False

    def test_report_survives_a_garbage_agents_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _fake_home(tmp_path, monkeypatch)
        payload = _install_zcode_carrier(home, agents=True, mcp=False)
        agents_dir = payload / "agents"
        (agents_dir / "subdir").mkdir()
        (agents_dir / "notes.txt").write_text("not an agent\n", encoding="utf-8")
        row = _zcode_row(home)
        assert row.state is AgentsSurfaceState.BUNDLED, (
            "non-markdown payload noise never flips the bundle proof"
        )
        assert row.unresolvable == 0, "non-agent files are not profiles"
