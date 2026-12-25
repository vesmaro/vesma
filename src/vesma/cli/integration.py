"""Vesma integration layer — deploy instructions/skills/prompts to agent harnesses.

This module is the engine behind the ``vesma integration *`` CLI
subcommands. It:

* Detects installed agent harnesses (Copilot, generic Copilot, Cursor) via
  ``integrations/targets.yaml``.
* Deploys the shipped pack (``integrations/{instructions,skills,prompts}/``)
  into each detected harness, stamping every file with a version header so
  later runs can detect stale files and safely uninstall only our own.
* Injects the always-on behavioral pack (``agents_md`` kind) as a stamped
  BEGIN/END block INTO the user's ``AGENTS.md``-standard file (targets
  ``agents``, ``zcode``, ``opencode``, ``codex``, ``claude-code``) — user
  content around the block is never touched.
* Registers the MCP server per target: additive JSON merges that preserve
  every other key (zcode, agents, cursor, claude-code, windsurf,
  opencode), a surgical TOML table merge for the Codex config (stdlib
  ``tomllib`` validation, byte-preserving outside the managed table), a
  TypeScript bridge for Pi, and the historical ``mcp-setup.sh`` fallback.
  Second-home guard: registration is skipped with an explicit note when
  the target home is not the process's ``$HOME``; additive-only: an
  existing ``vesma`` MCP entry is never rewritten or downgraded — the
  setup entry shape is written only when creating the entry (2026-12
  split-brain incident, card 86cf6972).
* Verifies deployed files against the current package version.
* Updates stale files in place.
* Uninstalls only stamped files — never user-created content.
* Deploys the canon JSON Schemas (``schemas`` kind) BYTE-IDENTICAL —
  never inline-stamped, because a schema file must stay valid JSON for
  schema validators; ownership is recorded in a sidecar manifest.

The version stamp is a Markdown HTML comment on the first non-shebang line::

    <!-- vesma-integration: v6.0.0 -->

This is invisible in rendered Markdown but trivially greppable. 6.0 is the
clean sheet (rebrand sweep contract v2, Zone A): only the current brand
generation is written and recognized — stamps from previous brand
generations do not prove ownership, so such files are treated as user
files and never touched by uninstall.

For the ``schemas`` kind the same discipline lives in a stamped JSON
sidecar manifest (``vesma-schemas.manifest.json``) written NEXT TO the
deployed schema files: it carries the deploy version, the pin provenance
and the sha256 of every deployed schema file.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

import yaml

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

__all__ = [
    "AGENTS_MD_BLOCK_RE",
    "DEFAULT_PRECEDENCE",
    "ENGINE_MANIFEST_NAME",
    "PRECEDENCE_MODES_KNOWN",
    "SCHEMAS_MANIFEST_NAME",
    "SCHEMAS_SOURCE_PIN",
    "ArtefactKind",
    "DeployResult",
    "DeployStatus",
    "IntegrationManager",
    "PluginCarrier",
    "SkillPruneResult",
    "Target",
    "TargetsConfig",
    "VerifyResult",
    "find_plugin_carrier",
    "load_engine_manifest",
    "load_targets",
    "read_agents_md_version",
    "render_agents_md_block",
    "schemas_manifest",
    "strip_agents_md_block",
    "validate_precedence",
]

# ── Constants ─────────────────────────────────────────────────────────────────

#: The stamp injected into every deployed file (first useful line).
#: 6.0 clean sheet (rebrand sweep contract v2, Zone A): the current
#: ``vesma-integration`` generation only — legacy-generation stamps do not
#: prove ownership and are never written.
STAMP_PATTERN = re.compile(r"<!--\s*vesma-integration:\s*v(\S+?)\s*-->")

#: Paired block markers for the ``agents_md`` deployment kind. Unlike file
#: stamps, an ``agents_md`` deployment lives INSIDE a user-owned file (an
#: ``AGENTS.md``-standard standing-instructions file), so the injected region
#: is wrapped in paired BEGIN/END comments and only that region is ever
#: mutated — user content around it is preserved byte-for-byte.
AGENTS_MD_BLOCK_RE = re.compile(
    r"<!--\s*vesma:integration:v(?P<version>\S+?)\s+BEGIN\s*-->\r?\n"
    r"(?P<body>.*?)"
    r"<!--\s*vesma:integration:v(?P<end_version>\S+?)\s+END\s*-->\r?\n?",
    re.DOTALL,
)

#: Artefact sub-directories inside the shipped ``integrations/`` pack.
ARTEFACT_DIRS: tuple[str, ...] = (
    "instructions",
    "skills",
    "agents",
    "prompts",
    "extensions",
    "schemas",
    "agents_md",
)

#: File extensions considered deployable (skip ``.gitkeep`` and READMEs).
DEPLOYABLE_SUFFIXES: tuple[str, ...] = (".md", ".yaml", ".yml", ".json", ".txt", ".ts")

#: Suffixes whose comment syntax requires a ``//`` prefix for the stamp
#: (TypeScript/JavaScript integration artefacts, e.g. the Pi bridge).
LINE_COMMENT_SUFFIXES: frozenset[str] = frozenset({".ts", ".js", ".mjs", ".cjs"})

#: Sidecar manifest written next to deployed schema files (kind
#: ``schemas``). JSON Schema files are deployed BYTE-IDENTICAL to the
#: canon pin — an inline ``<!-- -->`` stamp would make them invalid JSON —
#: so the version stamp, provenance and per-file checksums live here
#: instead. The manifest is a stamped file in the ordinary sense (its
#: raw text carries the regular version stamp), which keeps verify/uninstall
#: ownership detection uniform across kinds.
SCHEMAS_MANIFEST_NAME = "vesma-schemas.manifest.json"

#: Registered MCP server key per config format. 6.0 clean sheet: the
#: ``vesma`` key is the only one this pack registers, owns and removes.
MCP_SERVER_KEY = "vesma"

#: Codex (OpenAI Codex CLI) config root table for MCP servers —
#: ``[mcp_servers.<name>]`` in ``~/.codex/config.toml``. Handled by the
#: TOML-merge engine (ADR-0024 P-B.3), not the JSON one.
CODEX_MCP_ROOT = "mcp_servers"

#: Legacy VS Code editor "Local harness" MCP surface (top-level ``servers``
#: map — the shape the legacy ``mcp-setup.sh`` writes; upstream-deprecated,
#: removal announced for Feb 2027). Single-carrier (owner-ratified
#: 2026-12-08): NO target writes this file anymore — the Copilot harness
#: config (``~/.copilot/mcp-config.json``, the ``copilot`` target) is the
#: only user-level carrier. Targets that declare ``mcp.disabled: true``
#: (the retired ``generic-copilot`` registration) clean the stale vesma
#: entry out of this well-known file instead — see
#: :meth:`IntegrationManager._remove_legacy_editor_mcp_entry`.
LEGACY_VSCODE_MCP_CONFIG = Path("~/.config/Code/User/mcp.json")

#: Note reported when the single-carrier cleanup removed the stale vesma
#: entry from the legacy editor surface (S3 FileResult wording).
LEGACY_EDITOR_REMOVED_NOTE = "legacy editor registration removed (single-carrier since 6.x)"

#: A TOML table header line: ``[a.b]``, ``[[a.b]]``, optionally quoted and
#: commented. Group ``name`` carries the raw path between the brackets
#: (whitespace-trimmed; quotes are stripped by the caller when comparing).
TOML_TABLE_HEADER_RE = re.compile(r"^\s*\[\s*\[?(?P<name>[^\[\]]+?)\]?\s*\]\s*(?:#.*)?$")

#: Memory-switch precedence modes (ADR-0034, contract MS-0).
#:
#: ``overlay+mirror`` is the ONLY enforced mode: the deployed vesma pack
#: overlays the harness's own canon (local instructions win on divergence)
#: while memory writes mirror into the vesma store. ``replace`` and ``off``
#: are RECOGNIZED so targets.yaml / engine manifests can already name them,
#: but they are not enforced yet — they arrive with the spec-repo MS-1 wave
#: (honest staging per the ADR-0034 contract). An unknown mode is rejected
#: at parse time (fail-closed, never silently defaulted).
PRECEDENCE_OVERLAY_MIRROR = "overlay+mirror"
PRECEDENCE_REPLACE = "replace"
PRECEDENCE_OFF = "off"
#: The default and the only currently enforced mode.
DEFAULT_PRECEDENCE = PRECEDENCE_OVERLAY_MIRROR
#: Recognized-but-not-yet-enforced modes (documented for MS-1).
PRECEDENCE_MODES_ENFORCED: frozenset[str] = frozenset({PRECEDENCE_OVERLAY_MIRROR})
#: Every value ``precedence:`` may legally carry today.
PRECEDENCE_MODES_KNOWN: frozenset[str] = frozenset(
    {PRECEDENCE_OVERLAY_MIRROR, PRECEDENCE_REPLACE, PRECEDENCE_OFF}
)

#: Shipped engine manifest (memory-switch MS-0, ADR-0034) — generalized from
#: the Hermes ``plugin.yaml``. A PLAIN pack file: it describes the ENGINE (not
#: a per-harness artefact), so it ships inside the wheel (the ``integrations/``
#: force-include) but is deliberately NOT deployed by the kind loop — consumers
#: load it from the installed pack root via :func:`load_engine_manifest`.
ENGINE_MANIFEST_NAME = "engine-manifest.yaml"

#: Provenance of the vendored canon schemas (ADR-0003 pin protocol).
#: Bumping the pin changes these literals, the vendored files under
#: ``integrations/schemas/`` and their sha256 table in
#: ``integrations/schemas/README.md`` — in the same change.
SCHEMAS_SOURCE_PIN = {
    "repo": "github.com/vesmaro/vesma-canon",
    "tag": "canon-v1.0.1",
    "commit": "4484685f93079a2d3b42925ff207c3b1870ab5c9",
    # Per-file sha256 of the pinned schema content. Kept as a nested dict
    # with line breaks: file name + 64-hex digest cannot fit the 100-char
    # ruff line budget otherwise.
    "sha256": {
        "envelope.schema.json": (
            "81a7cc6e5edee88cabd8d45c270595e379e7fd078e6b165bbf4833541ca6b7e8"
        ),
        "checkpoint.schema.json": (
            "5fb40028e59d556e79b155240d9b606004627903da699a7593c6d4cb74353db1"
        ),
        "task.schema.json": ("c7528cc0e465e82cd1359f69635aa0ed624e81d4b2fd2c28d49ab76cf16087fc"),
        "decision.schema.json": (
            "3ac9bde8353bce0d955c0ff2c8edd1bb7962767d1859b863c508890209499943"
        ),
        "report.schema.json": ("084e03a3efb0ea7cf0fa9d6c5aa0474603030d72fbd05b2bb1e2225abe2297df"),
    },
}

# ── Plugin carrier (bootstrap-plugin design, owner-ratified 2026-12-08) ──────

#: Root of VS Code agent-plugin installs. The published skills-only carrier
#: lives under ``~/.vscode/agent-plugins/`` (today
#: ``github.com/Korrnals/vscode-plugins/plugins/vesma/``, later the hub
#: equivalent); when such a carrier is installed, it IS the MCP carrier and
#: the CLI must not write a duplicate user-config entry.
PLUGIN_CARRIER_ROOT = ".vscode/agent-plugins"

#: A carrier directory is ANY directory with this name that carries a
#: ``plugin.json`` manifest — the shape both the published layout and future
#: hub layouts produce.
PLUGIN_CARRIER_DIR_NAME = "vesma"
PLUGIN_CARRIER_MANIFEST = "plugin.json"

#: Harness-nested manifest directory of the published plugin form (M-slice
#: §3.B): the zcode cache and the hub stores keep the manifest at
#: ``.zcode-plugin/plugin.json`` — the LIVE L2/L3 layouts carry it ONLY
#: there (probed 2026-12-23), so every carrier probe walks the same
#: candidate list. Other positions (``.plugin/plugin.json`` — the VS Code
#: synced-customizations form, L5) are deliberately NOT carrier evidence.
ZCODE_MANIFEST_DIR = ".zcode-plugin"

#: Recognised manifest positions, PROBE ORDER FIRST: the flat
#: ``plugin.json`` is checked before the harness-nested form (a directory
#: carrying both reads as the flat layout). Each entry is
#: ``(relative manifest path, position label)``.
MANIFEST_CANDIDATES: tuple[tuple[str, str], ...] = (
    (PLUGIN_CARRIER_MANIFEST, PLUGIN_CARRIER_MANIFEST),
    (f"{ZCODE_MANIFEST_DIR}/{PLUGIN_CARRIER_MANIFEST}", ZCODE_MANIFEST_DIR),
)

#: Maximum recursion depth (directories below the agent-plugins root) the
#: carrier scan descends to. The known layout
#: ``github.com/Korrnals/vscode-plugins/plugins/vesma`` sits exactly at
#: depth 5; deeper trees are not traversed.
PLUGIN_CARRIER_MAX_DEPTH = 5

#: Store roots scanned for the vscode-face plugin carrier (Phase 1
#: cross-store detection, 6.23.4): the legacy ``~/.vscode/agent-plugins``
#: install dir plus the synced-customization store VS Code maintains at
#: ``~/.config/Code/agentPlugins`` — its layout is
#: ``vscode-synced-customization-agent-host-copilotcli-vesma/plugin.json``,
#: i.e. the carrier directory is NOT a flat ``vesma`` dir; it is matched
#: by directory-name tail (:func:`_is_carrier_dir_name`), the same
#: convention plugin-sync uses.
PLUGIN_CARRIER_STORE_ROOTS = (".vscode/agent-plugins", ".config/Code/agentPlugins")

#: The Copilot harness's own plugin store (Phase 1 store layout): hub
#: plugins installed through the Copilot harness live at
#: ``~/.copilot/installed-plugins/<marketplace>/<plugin>`` — scanned with
#: the same tail-matching discipline as the vscode-face stores.
COPILOT_STORE_ROOT = ".copilot/installed-plugins"

#: Distrobox home convention: sibling homes of the primary home live at
#: ``<home>/.distrobox/*/home``. The cross-home carrier probe (Phase 1)
#: scans these siblings bounded — read-only existence checks only, never
#: a write surface.
DISTROBOX_HOMES_GLOB = ".distrobox/*/home"

#: Environment-configurable list of EXTRA homes the cross-home carrier
#: probe covers beyond the primary home and its distrobox siblings
#: (colon-separated paths). Machine operators whose homes sit outside the
#: distrobox convention set this instead of patching code — machine
#: topology is configuration, never a hardcoded path list.
CARRIER_EXTRA_HOMES_ENV = "VESMA_INTEGRATION_EXTRA_HOMES"

#: The Copilot harness user MCP config (``~/.copilot/mcp-config.json``) —
#: the ONLY user-level carrier (single-carrier, owner-ratified 2026-12-08)
#: and the write the plugin-carrier skip guards: when a vesma bootstrap
#: plugin is installed under ``~/.vscode/agent-plugins/``, the CLI does not
#: write a duplicate entry here (carrier = plugin when present, else user
#: config).
COPILOT_HARNESS_MCP_CONFIG = Path("~/.copilot/mcp-config.json")

#: ``register_mcp`` note when the plugin carrier replaces the user-config
#: write (the single-carrier shift: plugin when present, else user config).
PLUGIN_CARRIER_MCP_NOTE = (
    "MCP handled by plugin carrier (agent-plugins/vesma) — user config not duplicated"
)

#: Root of the zcode harness plugin cache (hub ``agent-plugins`` installs):
#: the vesma plugin carrier for the zcode-family targets lives under
#: ``~/.zcode/cli/plugins/cache/agent-plugins/vesma/<version>/`` — the same
#: bootstrap-plugin design as the copilot carrier (owner-ratified
#: 2026-12-08; one-organism wave 2026-12-11).
ZCODE_CARRIER_ROOT = ".zcode/cli/plugins/cache/agent-plugins"

#: ``register_mcp`` note when the zcode plugin carrier replaces the harness
#: config write for the zcode-family targets: any vesma MCP record outside
#: the plugin is the vestige class of the zcode dedup (canon wave-3,
#: 2026-12-11) — minting it back while the carrier is installed resurrects
#: the record the owner demolished (incident 9e3d363f).
ZCODE_CARRIER_MCP_NOTE = (
    "MCP handled by the zcode plugin carrier (agent-plugins/vesma) — harness config not duplicated"
)

#: Target names whose MCP registration is owned by the zcode plugin carrier
#: when one is installed: the ``zcode`` harness config itself and the
#: generic ``agents`` compat layer (both were demolished as vestiges by the
#: zcode dedup). Keyed by TARGET NAME, not ``mcp_format`` — the ``agents``
#: format is shared with cursor/claude-code/windsurf, which have no zcode
#: plugin carrier and keep their own registration story.
ZCODE_CARRIER_TARGETS = frozenset({"zcode", "agents"})

#: ``deploy`` note for the skills artefact kind on the zcode-family targets
#: (carrier-skills wave, 2026-12-14): the plugin carrier carries the SAME
#: skills the CLI once deployed flat, so a live carrier owns the skills
#: surface — the flat deploy leg is skipped and the stamped flat copies
#: found in the destination are removed. Skipping without the sweep would
#: resurrect the duplicate layer: the 6.21.0 self-update re-deploy minted
#: the flat skills back beside the live carrier (the exact vestige class
#: the owner demolished in canon wave-3 — plugin = skills carrier, CLI =
#: supervisor, «не дублируется»).
ZCODE_CARRIER_SKILLS_NOTE = (
    "flat skills handled by the vesma plugin carrier (agent-plugins/vesma) "
    "— flat copies removed (stamped-only)"
)

#: Target names whose flat skills deploy is ALSO suppressed by a live
#: vscode hub carrier (dual-surface retire, 6.23.3 train): only the
#: ``agents`` compat layer. ``~/.agents/skills`` is read by BOTH
#: carrier-bearing faces — the zcode harness cache carrier
#: (:func:`find_zcode_plugin_carrier`) and the VS Code agent-plugins
#: carrier (:func:`find_plugin_carrier`) — so EITHER face owning the
#: plugin surface makes the flat CLI copies the visible duplicate layer
#: the owner demolished. The zcode target's own skills dir is read only
#: by the zcode harness (the zcode-carrier gate already covers it), and
#: the copilot target no longer deploys skills at all (amendment A2, the
#: Phase 2 triple-surface retire — the carrier owns
#: ``~/.copilot/skills``, stamped leftovers heal via ``vesma doctor
#: heal``). CLI-only machines — no
#: carrier of either face — keep the flat-copy behavior unchanged.
AGENTS_COMPAT_SKILLS_TARGETS = frozenset({"agents"})

#: Name prefix of the CLI-minted flat skill copies — every pack skill is
#: named ``vesma-*``. The prune mover (``IntegrationManager
#: .prune_duplicate_skills``) only ever relocates entries with this prefix
#: AND a valid ``vesma-integration`` stamp somewhere inside; anything else
#: in the directory is user property and stays untouched (same discipline
#: as the carrier sweep and :meth:`_remove_orphans`).
VESMA_SKILL_PREFIX = "vesma-"

#: Target names whose FLAT agents deploy (:data:`ArtefactKind.AGENTS`) is
#: owned by a live vesma plugin carrier THAT BUNDLES the agents payload
#: (HIM wave 2026-12-24, doctrine «частное над общим», card b192f6c9 —
#: the agents twin of the carrier-skills skip). Only ``zcode`` declares
#: an ``agents`` deploy surface in the shipped registry; a future target
#: joins this table by NAME, the same registry-keyed discipline as
#: :data:`ZCODE_CARRIER_TARGETS` — never by hardcoded paths.
AGENTS_CARRIER_TARGETS = frozenset({"zcode"})

#: Carrier faces whose plugin payload is read as the agents surface of
#: those targets. Only the zcode harness cache proves a private agents
#: layer (the hub-store faces have no harness here that consumes a flat
#: agents directory beside them).
AGENTS_CARRIER_FACES = frozenset({"zcode-cache"})

#: ``deploy`` note for the agents artefact kind under an agents-bundling
#: carrier (the agents twin of :data:`ZCODE_CARRIER_SKILLS_NOTE`): the
#: plugin payload IS the agent surface, the CLI writes no flat copies and
#: sweeps the stamped ones the previous release minted.
ZCODE_CARRIER_AGENTS_NOTE = (
    "flat agents handled by the vesma plugin carrier (agent-plugins/vesma) "
    "— flat copies removed (stamped-only)"
)

#: Per-channel MCP tool naming for the pack agents (2026-12-15): an MCP
#: server raised by a harness PLUGIN is session-visible under the
#: ``mcp__plugin_<plugin>_<server>__<tool>`` namespace (verified against
#: the zcode harness bundle) — for the vesma plugin (server ``vesma``)
#: that is ``mcp__plugin_vesma_vesma__<tool>``. The bare
#: ``mcp__vesma__vesma_<tool>`` spelling is only valid when the server is
#: registered manually in the harness config. A bare-named ``tools:``
#: list under a plugin deployment makes the harness REFUSE the agent
#: spawn entirely ("Required MCP tool is not available in the parent MCP
#: snapshot") — so the deploy leg rewrites the agents' ``tools:`` lists
#: to the prefixed form when a zcode plugin carrier serves MCP, and keeps
#: the bare form for manual-config deployments.
BARE_TOOL_PREFIX = "mcp__vesma__"
#: The server name the bare prefix itself carries (``mcp__vesma__`` →
#: server ``vesma``) — what a bare tool references INSTEAD of a
#: plugin-form composite, so the report names the server, never the tool.
BARE_TOOL_SERVER = "vesma"
PLUGIN_TOOL_PREFIX = "mcp__plugin_vesma_vesma__"


def rewrite_plugin_tool_names(content: str) -> str:
    """Bare ``mcp__vesma__<tool>`` tool names -> the plugin-carrier form.

    The rewrite boundary is the server namespace ``mcp__vesma__`` (the
    tool name itself keeps its ``vesma_`` lead:
    ``mcp__vesma__vesma_search`` -> ``mcp__plugin_vesma_vesma__vesma_search``).
    Idempotent — the plugin form does not contain the bare prefix and
    passes through unchanged.
    """
    return content.replace(BARE_TOOL_PREFIX, PLUGIN_TOOL_PREFIX)


@dataclass(frozen=True)
class PluginCarrier:
    """A detected vesma bootstrap-plugin carrier (2026-12-08 design).

    ``version`` is parsed from the carrier's ``plugin.json`` when the
    manifest is readable and carries a string ``version``; ``None``
    otherwise (the carrier still counts — presence of the manifest is the
    carrier signal, the version is display metadata).

    ``payload`` is the directory whose ``skills/`` subdirectory carries
    the vesma skills payload — for a versioned zcode-cache layout that is
    the WINNING version directory (the one whose
    ``.zcode-plugin/plugin.json`` was selected), not the ``vesma`` parent
    (:func:`find_zcode_plugin_carrier`; R13 leg-3 fix). ``None`` means
    «probe :attr:`root` itself» — the flat layouts keep the payload
    beside the manifest. Display surfaces (doctor, redirect report) keep
    showing :attr:`root`; payload consumers go through
    :func:`carrier_skills_payload_dir`.
    """

    root: Path
    version: str | None
    payload: Path | None = None
    #: Where the manifest was proven when the carrier was detected
    #: (M-slice §3.B honesty): ``"plugin.json"`` (top position),
    #: ``".zcode-plugin"`` (harness-nested), ``"registry"`` (the harness
    #: registry claimed it, no manifest the probes recognise) — ``None``
    #: for hollow-presence carriers and pre-provenance construction sites.
    manifest_position: str | None = None


def carrier_skills_payload_dir(carrier: PluginCarrier) -> Path:
    """The directory whose ``skills/`` subdirectory carries the payload.

    The single payload-probe root for every consumer (healer leg 3, the
    heal plan's duplicate predicate): ``carrier.payload`` when the
    detector pinned one (versioned zcode-cache layout), else
    ``carrier.root`` (flat layouts, store faces).
    """
    return carrier.payload if carrier.payload is not None else carrier.root


def carrier_agents_payload_dir(carrier: PluginCarrier) -> Path:
    """The ``agents/`` payload directory of a carrier.

    The same payload root the skills probe uses (:func:`
    carrier_skills_payload_dir` — the winning version dir for the
    versioned zcode-cache layout, the carrier dir for flat layouts): the
    hub payload fix (card b192f6c9 front 1) ships ``agents/`` beside
    ``skills/`` inside the plugin bundle.
    """
    return carrier_skills_payload_dir(carrier) / "agents"


def carrier_bundles_agents(carrier: PluginCarrier) -> bool:
    """Whether a carrier PROVABLY bundles the agents surface in its payload.

    The layout fact, not a claim: ``<payload>/agents/`` exists and holds
    at least one markdown file. A manifest field without the directory
    proves nothing (the same honesty rule as :func:`_payload_skill_names`
    — no provable private layer, no ownership claim), so a carrier of a
    hub version that predates the agents payload fix keeps the flat CLI
    fallback fully deployed. Pure filesystem, fail-soft on unreadable
    trees (an OSError is a miss, never an error).
    """
    agents = carrier_agents_payload_dir(carrier)
    try:
        return any(child.is_file() and child.suffix.lower() == ".md" for child in agents.iterdir())
    except OSError:
        return False


def _is_carrier_dir_name(name: str) -> bool:
    """Tail-match a carrier directory name (the plugin-sync convention).

    The exact carrier name covers the flat layouts (``agent-plugins/vesma``,
    the zcode cache); the ``-vesma`` tail covers store layouts that
    namespace the plugin into a longer directory name
    (``vscode-synced-customization-agent-host-copilotcli-vesma``); the
    ``-zcode`` suffix class (M-slice §3.B) covers the hub-slug forms this
    machine actually produces — ``vesma-zcode`` exact and
    ``file-…-plugins-vesma-zcode`` tailed (live L2 probe, 2026-12-23). A
    directory whose name merely CONTAINS ``vesma`` is not a carrier; the
    tail alone is not sufficient either — tail-matched directories must
    also pass the manifest product-name check
    (:func:`_manifest_declares_vesma`).
    """
    for base in (PLUGIN_CARRIER_DIR_NAME, f"{PLUGIN_CARRIER_DIR_NAME}-zcode"):
        if name == base or name.endswith(f"-{base}"):
            return True
    return False


def _manifest_in_dir(directory: Path) -> tuple[Path, str] | None:
    """Locate a RECOGNISED carrier manifest inside one directory (§3.B).

    Returns ``(manifest path, position label)``; probe order:
    top-level ``plugin.json`` first, then ``.zcode-plugin/plugin.json``.
    Any other nesting (``.plugin/``, ``.weird/``) is NOT evidence — L5
    (VS Code synced customizations) lives there and is never a vesma
    carrier. Pure existence checks: an unreadable tree is a miss, never
    an error.
    """
    for rel, position in MANIFEST_CANDIDATES:
        candidate = directory / rel
        try:
            if candidate.is_file():
                return candidate, position
        except OSError:
            continue
    return None


def _manifest_declares_vesma(manifest: Path) -> bool:
    """Whether ``plugin.json`` names the PRODUCT as ``vesma`` (§3.B).

    The tail-name class is shared infrastructure (hub slugs namespace
    every hub plugin the same way); the manifest name is the payload
    sign that separates OUR plugin from a foreign one whose slug merely
    ends in the tail (the gcw-vesma class, design risk 2). Unreadable
    or malformed manifests cannot PROVE the name — they fail the check.
    Exact-name carriers keep the bare presence contract at the call
    sites (this function is applied to TAIL matches only).
    """
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(data, dict) and data.get("name") == PLUGIN_CARRIER_DIR_NAME


def _manifest_declares_skills_payload(manifest: Path, carrier_dir: Path) -> bool:
    """True when ``plugin.json`` declares skills AND the directory exists.

    The payload sign for a tail-matched store directory (R13 match
    narrowing): the manifest carries a non-empty ``skills`` field (the
    published vesma shape is ``"skills": "./skills"``; store manifests
    may list skill names) and the ``skills/`` directory exists on disk
    beside the manifest. A tail-matched plugin of ANOTHER product
    (``gcw-vesma`` v0.6.0 declares two skills but ships no ``skills/``
    directory) fails the sign and is not our carrier.
    """
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    skills = data.get("skills")
    declared = (isinstance(skills, str) and bool(skills.strip())) or (
        isinstance(skills, list) and bool(skills)
    )
    if not declared:
        return False
    return (carrier_dir / "skills").is_dir()


def _select_version_child_carrier(
    parent: Path, *, tail_requires_payload: bool, exact: bool
) -> PluginCarrier | None:
    """Pick the carrier among a parent directory's INSTALL children (§3.B).

    The hub stores namespace one plugin into a parent directory whose
    payload lives in per-install CHILDREN — version names in the zcode
    cache (``vesma/6.23.6/.zcode-plugin/plugin.json``), opaque hashes in
    the VS Code hub slug (L2, ``…-vesma-zcode/1a27f600307/.zcode-plugin/
    plugin.json``). Winner selection mirrors :func:`find_zcode_plugin_carrier`
    exactly: children with a RECOGNISED manifest position, dotted-numeric
    max-version wins (the manifest's version, falling back to the child
    directory name), ties broken deterministically by the child name. The
    returned carrier keeps ``root=parent`` for display and pins
    ``payload`` to the winning child (the skills live beside the winner's
    manifest, not in the parent).

    ``exact`` marks an exact-name parent (``vesma``): the bare presence
    contract skips the product-name re-check (the DIRECTORY is the
    claim). Tailed parents must prove ``name=="vesma"`` in every
    candidate manifest, and under ``tail_requires_payload`` additionally
    the R13 payload sign.
    """
    try:
        children = sorted(parent.iterdir())
    except OSError:
        return None
    winners: list[tuple[tuple[int, ...], str, Path, str]] = []
    for child in children:
        if not child.is_dir():
            continue
        located = _manifest_in_dir(child)
        if located is None:
            continue
        manifest, position = located
        if not exact:
            if not _manifest_declares_vesma(manifest):
                continue
            if tail_requires_payload and not _manifest_declares_skills_payload(manifest, child):
                continue
        version = _read_plugin_version(manifest) or child.name
        winners.append((_version_sort_key(version), version, child, position))
    if not winners:
        return None
    winners.sort(key=lambda item: (item[0], item[1], str(item[2])))
    _key, version, winner, position = winners[-1]
    return PluginCarrier(root=parent, version=version, payload=winner, manifest_position=position)


def _carrier_in_directory(
    directory: Path, *, tail_requires_payload: bool = False
) -> PluginCarrier | None:
    """One candidate directory's carrier verdict: direct manifest first,
    then the install children (:func:`_select_version_child_carrier`).

    Presence contracts unchanged: the exact name keeps the bare signal
    (an unreadable manifest still counts, ``version=None``); a tail match
    must additionally prove the product name in the manifest, and under
    ``tail_requires_payload`` the R13 skills-payload sign.
    """
    exact = directory.name == PLUGIN_CARRIER_DIR_NAME
    if not (exact or _is_carrier_dir_name(directory.name)):
        return None
    located = _manifest_in_dir(directory)
    if located is not None:
        manifest, position = located
        if not exact:
            if not _manifest_declares_vesma(manifest):
                return None
            if tail_requires_payload and not _manifest_declares_skills_payload(manifest, directory):
                return None
        return PluginCarrier(
            root=directory, version=_read_plugin_version(manifest), manifest_position=position
        )
    return _select_version_child_carrier(
        directory, tail_requires_payload=tail_requires_payload, exact=exact
    )


def _scan_store_for_carrier(
    root: Path, *, tail_requires_payload: bool = False
) -> PluginCarrier | None:
    """Bounded depth-first scan of one store root for a carrier directory.

    A carrier directory tail-matches the carrier name classes
    (:func:`_is_carrier_dir_name`) and carries a RECOGNISED manifest —
    top-level ``plugin.json`` or the harness-nested
    ``.zcode-plugin/plugin.json``, directly in it or in one of its
    install children (L2, M-slice §3.B). Cheap by contract: pure
    filesystem, no network, early-exit on the first hit (deterministic
    order); an unreadable subtree is skipped, never fatal for a presence
    scan.

    ``tail_requires_payload`` narrows the match for the Copilot harness
    store: there the tail alone is not enough — the directory ALSO needs
    the manifest payload sign (:func:`_manifest_declares_skills_payload`),
    because that store hosts third-party plugins whose names legitimately
    end in a vesma tail (``gcw-vesma``). The exact name keeps the bare
    presence contract. The vscode face leaves the flag off: its stores
    namespace OUR plugin into long tail-matched names, so the tail-match
    is load-bearing there.
    """
    if not root.is_dir():
        return None
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        directory, depth = stack.pop()
        try:
            children = sorted(directory.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir():
                continue
            carrier = _carrier_in_directory(child, tail_requires_payload=tail_requires_payload)
            if carrier is not None:
                return carrier
            if depth + 1 < PLUGIN_CARRIER_MAX_DEPTH:
                stack.append((child, depth + 1))
    return None


def find_plugin_carrier(home: Path) -> PluginCarrier | None:
    """Locate an installed vesma plugin carrier under this home (vscode face).

    Scans every :data:`PLUGIN_CARRIER_STORE_ROOTS` root under ``<home>/``
    (bounded depth, :data:`PLUGIN_CARRIER_MAX_DEPTH`) for a directory
    that tail-matches the carrier name and carries a
    :data:`PLUGIN_CARRIER_MANIFEST` manifest — covering the legacy
    ``.vscode/agent-plugins`` flat layout AND the synced-customization
    store ``.config/Code/agentPlugins`` (Phase 1 store layouts, 6.23.4).
    A carrier directory WITHOUT the manifest is not a carrier and the
    scan keeps descending (a deeper carrier still counts).
    """
    for store_root in PLUGIN_CARRIER_STORE_ROOTS:
        carrier = _scan_store_for_carrier(home / store_root)
        if carrier is not None:
            return carrier
    return None


def _version_sort_key(version: str) -> tuple[int, ...]:
    """Dotted-version sort key — numeric chunks compare as ints, garbage low."""
    key: list[int] = []
    for chunk in version.replace("-", ".").split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        key.append(int(digits) if digits else -1)
    return tuple(key)


def find_zcode_plugin_carrier(home: Path) -> PluginCarrier | None:
    """Locate an installed vesma plugin carrier in the zcode harness cache.

    Scans ``<home>/.zcode/cli/plugins/cache/agent-plugins/vesma`` — the
    layout the zcode harness produces when the hub ``agent-plugins``
    marketplace installs or updates the plugin (version directories like
    ``6.19.0/``, each carrying ``.zcode-plugin/plugin.json``; flat layouts
    with a manifest directly in the ``vesma`` directory are honoured too).
    Pure filesystem, no network; when several version directories carry
    readable manifests, the highest one wins (dotted-numeric compare, a
    manifest without a version field falls back to its directory name).

    Same presence contract as :func:`find_plugin_carrier`: the version is
    display metadata, PRESENCE is the carrier signal — a harness-managed
    ``vesma`` cache directory whose manifests are unreadable still counts
    (``version=None``), so a corrupt cache never re-opens the vestige-mint
    window. The zcode-family targets (:data:`ZCODE_CARRIER_TARGETS`) treat
    this carrier as the MCP owner — the CLI never mints harness-config
    records beside it (one-organism wave, 2026-12-11; zcode dedup canon
    wave-3, incident 9e3d363f).

    The payload root (:attr:`PluginCarrier.payload`) is pinned to the
    WINNING version directory when a versioned layout is selected — the
    skills payload lives beside the version's own manifest, not in the
    ``vesma`` parent (the parent carries only the version directories;
    R13 leg-3 fix, the live R12 heal loop). Flat layouts and hollow
    caches keep ``payload=None`` (probe :attr:`PluginCarrier.root`).
    """
    vesma = home / ZCODE_CARRIER_ROOT / PLUGIN_CARRIER_DIR_NAME
    if not vesma.is_dir():
        return None
    located = _manifest_in_dir(vesma)
    if located is not None:
        manifest, position = located
        return PluginCarrier(
            root=vesma, version=_read_plugin_version(manifest), manifest_position=position
        )
    carrier = _select_version_child_carrier(vesma, tail_requires_payload=False, exact=True)
    if carrier is not None:
        return carrier
    return PluginCarrier(root=vesma, version=None)


def _read_plugin_version(manifest: Path) -> str | None:
    """Parse the carrier version from ``plugin.json`` (None when unusable)."""
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) and version else None


def find_copilot_store_carrier(home: Path) -> PluginCarrier | None:
    """Locate a vesma plugin carrier in the Copilot harness's own store.

    Scans ``<home>/`` + :data:`COPILOT_STORE_ROOT` — the layout the
    Copilot harness produces when the hub ``agent-plugins`` marketplace
    installs the plugin (``installed-plugins/<marketplace>/<plugin>/``,
    the plugin directory tail-matching the carrier name and carrying a
    ``plugin.json`` manifest; Phase 1 store layout, 6.23.4). Match
    narrowed (R13): the carrier is a directory named EXACTLY ``vesma``,
    or a ``-vesma``-tailed directory whose manifest carries the payload
    sign (:func:`_manifest_declares_skills_payload`) — the store hosts
    third-party plugins with legitimate ``-vesma`` tails (``gcw-vesma``),
    which a bare tail-match wrongly claimed. The exact name keeps the
    presence contract (a hollow exact-name carrier still counts; the
    heal plan's payload predicate refuses it loudly).
    """
    return _scan_store_for_carrier(home / COPILOT_STORE_ROOT, tail_requires_payload=True)


# ── Cross-home carrier probe (Phase 1, 6.23.4; M-slice §3.A up-search) ───────

#: Hard cap of the discovered-home list (M-slice §3.A safety invariant 3):
#: the machine probe is bounded by contract; an exotic topology globbing
#: into hundreds of boxes never turns the carrier probe into a walk.
CROSS_HOME_CAP = 16

#: Container-mount prefix under which the machine host tree is readable
#: from a distrobox runtime when the direct path is not (M-slice §3.A):
#: ``/run/host/<absolute host path>``. Read-only probe surface, same
#: guards as the direct form; monkeypatchable because it is a module
#: constant resolved at call time.
RUN_HOST_PREFIX = "/run/host"

#: Name of the distrobox marker directory inside the machine host home —
#: the anchor the container up-search (:func:`_distrobox_machine_root`)
#: climbs through, never beyond (invariant 4: the search stops at the
#: FIRST ``.distrobox`` component).
_DISTROBOX_MARKER = ".distrobox"


def _stat_uid(path: Path) -> int | None:
    """Owning uid of ``path`` (stat follows symlinks), None on any error.

    Seam for the probe's uid guard AND its pin tests — a probe must
    never TRUST a discovered home it cannot attribute to this user (or
    root, the container-mount owner class).
    """
    try:
        return os.stat(path).st_uid
    except OSError:
        return None


def _probe_home_ok(path: Path) -> bool:
    """Whether an AUTO-DISCOVERED home may join the read-only probe list.

    §3.A invariant 2, applied UNIFORMLY (spot-check S-P2): a real
    directory whose owner (after following symlinks) is this user or
    root — every auto-discovered candidate (the A-2 host anchor and both
    distrobox sibling globs) passes through here. A symlink into a
    foreign-uid tree fails the uid check and is skipped — the probe
    never pokes at homes the operator does not own. The operator channel
    (``--home`` and :data:`CARRIER_EXTRA_HOMES_ENV`) is NOT gated here by
    design: explicit configuration is trusted input (documented in
    :func:`known_homes`).
    """
    uid = _stat_uid(path)
    return uid is not None and uid in (os.getuid(), 0)


def _distrobox_machine_root(home: Path) -> Path | None:
    """Pure path computation: ``<root>/.distrobox/<box>/home`` → ``<root>``.

    The container anchor (M-slice §3.A A-2): agent shell sessions run
    INSIDE a distrobox, ``$HOME=<root>/.distrobox/<box>/home`` — the
    host home and its sibling boxes are invisible to a glob anchored at
    the container home. Computed from path components only (existence
    of the anchor is proven by the caller through the guards); never
    climbs past the first ``.distrobox`` component (invariant 4).
    """
    if home.name != "home":
        return None
    parents = list(home.parents)
    if len(parents) < 3:
        return None
    if parents[1].name != _DISTROBOX_MARKER:
        return None
    return parents[2]


def _resolved_key(path: Path) -> str:
    """Dedup key of a home candidate (resolve follows symlinks; a path
    that cannot resolve is keyed by itself)."""
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)


def known_homes(primary: Path | None = None) -> list[Path]:
    """Homes of this machine the carrier probe covers (bounded, read-only).

    Order (deterministic, keeps the :func:`freshest_sighting` primary-
    first tie-break): the primary (served) home first; from a CONTAINER
    home, the machine host home next — found by the §3.A A-2 up-search
    (direct path, else the :data:`RUN_HOST_PREFIX` mount form), uid-
    guarded — with the host root's distrobox siblings behind it; then the
    primary's own distrobox-convention siblings
    (:data:`DISTROBOX_HOMES_GLOB`); then the :data:`CARRIER_EXTRA_HOMES_ENV`
    configured extras (colon-separated). Duplicates (per
    ``Path.resolve()``) and non-existent paths are dropped; the list is
    capped at :data:`CROSS_HOME_CAP`. GUARD DISCIPLINE (security spot-check,
    card c5754131): EVERY auto-discovered home — the A-2 host anchor and
    BOTH distrobox sibling globs — passes the uid guard
    (:func:`_probe_home_ok`); the :data:`CARRIER_EXTRA_HOMES_ENV` extras
    are deliberately NOT gated: explicit operator configuration is the
    documented trust channel (same posture as ``--home``). The probe is a
    set of cheap READ-ONLY existence checks, never a write surface —
    writes stay scoped to the explicitly served home by the CLI contract.
    The ops rule «run update only from the carrier home» stays the
    documented fallback for a carrier living outside every probed home
    (probe-uncovered machine topology).
    """
    home = primary if primary is not None else Path.home()
    homes: list[Path] = [home]
    seen: set[str] = {_resolved_key(home)}

    def _add(candidate: Path, *, guarded: bool) -> bool:
        if len(homes) >= CROSS_HOME_CAP:
            logger.debug("known_homes: cap %d reached, dropping %s", CROSS_HOME_CAP, candidate)
            return False
        key = _resolved_key(candidate)
        if key in seen:
            return False
        if not candidate.is_dir():
            return False
        if guarded and not _probe_home_ok(candidate):
            logger.debug("known_homes: uid/visibility guard rejected %s", candidate)
            return False
        seen.add(key)
        homes.append(candidate)
        return True

    # A-2 container up-search: host home, then the host's own siblings —
    # every AUTO-DISCOVERED candidate is uid-guarded (uniform, spot-check
    # S-P2); only the env-extras below are the trusted operator channel.
    # A rejected host root means its whole subtree is not globbed either
    # (invariant 2).
    machine = _distrobox_machine_root(home)
    host: Path | None = None
    if machine is not None:
        if _add(machine, guarded=True):
            host = machine
        else:
            alternate = Path(f"{RUN_HOST_PREFIX}{machine}")
            if _add(alternate, guarded=True):
                host = alternate
    glob_anchor = host if host is not None else home
    try:
        siblings = sorted(glob_anchor.glob(DISTROBOX_HOMES_GLOB))
    except OSError:
        siblings = []
    for candidate in siblings:
        _add(candidate, guarded=True)
    if host is not None and glob_anchor is not home:  # keep the primary's own glob too
        try:
            own = sorted(home.glob(DISTROBOX_HOMES_GLOB))
        except OSError:
            own = []
        for candidate in own:
            _add(candidate, guarded=True)
    for chunk in os.environ.get(CARRIER_EXTRA_HOMES_ENV, "").split(os.pathsep):
        chunk = chunk.strip()
        if not chunk:
            continue
        # NOT guarded by design: CARRIER_EXTRA_HOMES_ENV is explicit
        # operator input (the documented trust channel, like --home).
        _add(Path(chunk).expanduser(), guarded=False)
    return homes


@dataclass(frozen=True)
class CarrierSighting:
    """One carrier detection event: which store face, in which home.

    ``face`` is one of the :data:`CARRIER_DETECTORS` faces (``vscode``,
    ``zcode-cache``, ``copilot-store``) — the owning channel of a refresh
    is keyed on it (A1 redirect report).
    """

    face: str
    home: Path
    carrier: PluginCarrier


#: Every carrier detector keyed by its store face. The face names the
#: OWNING CHANNEL for the A1 redirect report: ``zcode-cache`` →
#: :data:`ZCODE_CARRIER_REDIRECT_COMMAND`; the synced stores (``vscode``,
#: ``copilot-store``) are fed by the agent-plugins hub release train.
CARRIER_DETECTORS: tuple[tuple[str, Callable[[Path], PluginCarrier | None]], ...] = (
    ("vscode", find_plugin_carrier),
    ("zcode-cache", find_zcode_plugin_carrier),
    ("copilot-store", find_copilot_store_carrier),
)

#: Every carrier face at once — the owning set for surfaces a hub plugin
#: face serves regardless of which store it came from (the ``agents``
#: compat layer is compat-read by every carrier-bearing harness face;
#: the copilot harness's MCP skip fires on any face's carrier).
ALL_CARRIER_FACES: frozenset[str] = frozenset(face for face, _ in CARRIER_DETECTORS)


# ── Hybrid registry probe (M-slice §3.B, advisory + fail-soft) ────────────────

#: Harness installation registries consulted BEFORE the file scan. They are
#: third-party formats (VS Code / zcode own data — design risk 1), parsed
#: shape-tolerantly; a registry NEVER becomes a write surface and NEVER
#: outranks a file-proven carrier. ``zcode-cache`` face: the harness's
#: installed-plugin registry; ``vscode`` face: the agent-plugins cache
#: (live-probed 2026-12-23: currently a ``[{uri, nonce}]`` marketplace list
#: with no plugin rows — parses to zero claims, which is the honest
#: outcome, not a failure).
_REGISTRY_SOURCES: tuple[tuple[str, str, str], ...] = (
    (".zcode/cli/plugins/installed_plugins.json", "zcode-cache", ZCODE_CARRIER_ROOT),
    (".vscode/agent-plugins/cache.json", "vscode", ".vscode/agent-plugins"),
)


@dataclass(frozen=True)
class RegistryClaim:
    """One ``name == "vesma"`` row of a harness installation registry.

    ``exists`` is the honest disk truth: the registry claims an install,
    the probe checked whether the directory is still there. A ``gone``
    claim is a STALE carrier — reported, never hidden (design §3.B:
    «registry says installed, directory gone» — the redirect it implies
    stays in force).
    """

    face: str
    home: Path
    version: str | None
    install_path: Path
    exists: bool
    source: Path


def _registry_rows(payload: object) -> list[dict[str, Any]]:
    """Shape-tolerant row extraction: a list, or ``{"plugins": list|map}``."""
    rows = payload.get("plugins", []) if isinstance(payload, dict) else payload
    if isinstance(rows, dict):
        rows = list(rows.values())
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


#: Size cap for reading an advisory registry file before parsing (spot-
#: check S-P3a): a third-party JSON that grew past this is corrupt or not
#: what we think it is — reading it into memory would turn a cheap probe
#: into an unbounded one. Skipping is silent-but-logged, never fatal.
REGISTRY_MAX_BYTES = 4 * 1024 * 1024


def registry_claims(home: Path) -> list[RegistryClaim]:
    """Read the harness registries under one home for vesma install rows.

    Advisory by contract: any unreadable/unparsable file, any file beyond
    :data:`REGISTRY_MAX_BYTES` (S-P3a), any row without a usable
    ``installPath`` (or its ``path`` alias) outside the face's store root
    (containment — the claim must name a path in the home tree the probe
    is allowed to look at), or a row whose product name is not ``vesma``
    yields silence, never an exception and never a claim. At most ONE
    claim per face is returned: when a registry carries several vesma
    rows (re-install history drift) the MAX dotted-numeric version wins
    (untangleable versions sort low, ties keep the first row —
    deterministic; review P3-5 — never last-wins).
    """
    best: dict[str, RegistryClaim] = {}
    for rel, face, root_rel in _REGISTRY_SOURCES:
        source = home / rel
        if not source.is_file():
            continue
        try:
            size = source.stat().st_size
        except OSError:
            continue
        if size > REGISTRY_MAX_BYTES:
            logger.debug(
                "carrier registry %s exceeds the %d-byte advisory cap (skipped)",
                source,
                REGISTRY_MAX_BYTES,
            )
            continue
        try:
            payload = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            logger.debug("carrier registry %s unreadable (advisory, skipped)", source)
            continue
        store_root = (home / root_rel).resolve()
        for row in _registry_rows(payload):
            if row.get("name") != PLUGIN_CARRIER_DIR_NAME:
                continue
            raw = row.get("installPath") or row.get("path")
            if not isinstance(raw, str) or not raw:
                continue
            try:
                install = Path(raw)
                if not install.is_relative_to(store_root):
                    continue
            except (OSError, ValueError):
                continue
            version = row.get("version")
            claim = RegistryClaim(
                face=face,
                home=home,
                version=version if isinstance(version, str) and version else None,
                install_path=install,
                exists=install.is_dir(),
                source=source,
            )
            current = best.get(face)
            if current is None or _version_sort_key(claim.version or "") > _version_sort_key(
                current.version or ""
            ):
                best[face] = claim
    return list(best.values())


def carrier_report_version(sighting: CarrierSighting, home: Path | None = None) -> str | None:
    """The version a REPORT should show for a sighting (M-slice §3.B).

    The file-proven manifest version wins; a hollow-presence sighting
    (directory there, manifests unreadable) is honestly supplemented by
    the registry's row for the same face/home — the version then comes
    from advisory data and the report says so via the position tag. The
    ``home`` parameter is accepted for call-site clarity (claims are read
    from the SIGHTING's home; probes are per-home).
    """
    del home  # the sighting already names its home
    if sighting.carrier.version:
        return sighting.carrier.version
    for claim in registry_claims(sighting.home):
        if claim.face == sighting.face and claim.exists:
            return claim.version
    return None


def discover_carriers(primary: Path | None = None) -> list[CarrierSighting]:
    """Run every carrier detector across every known home (read-only).

    Phase 1 cross-home probe (6.23.4): a carrier installed in ANY home of
    this machine (primary + distrobox siblings + configured extras, plus
    the §3.A container up-search) counts — the validator's freshness
    verdict and doctor's carrier-owned class are machine-level, matching
    the ratified machine-level carrier gates (dual-surface retire,
    6.23.3). M-slice hybrid (§3.B): a face the file scan cannot prove is
    synthesised from a registry claim whose install directory is PRESENT
    (tagged ``manifest_position="registry"``) — the registry is advisory
    but where it names the exact install path, that is stronger evidence
    than an unproven glob; a file sighting is never replaced, and a
    ``gone`` claim is never a sighting (the honest line belongs to
    ``integration detect``). Deterministic order: homes in
    :func:`known_homes` order, detectors in :data:`CARRIER_DETECTORS`
    order. TOCTOU (accepted residual, review 2026-12-18): the sighting
    is a point-in-time probe — a carrier installed between the probe and
    a write yields one flat duplicate that the next run's sweep removes.
    """
    sightings: list[CarrierSighting] = []
    for home in known_homes(primary):
        present_claims = {claim.face: claim for claim in registry_claims(home) if claim.exists}
        for face, detector in CARRIER_DETECTORS:
            carrier = detector(home)
            if carrier is None and face in present_claims:
                claim = present_claims.pop(face)
                carrier = PluginCarrier(
                    root=claim.install_path,
                    version=claim.version,
                    manifest_position="registry",
                )
            if carrier is not None:
                sightings.append(CarrierSighting(face=face, home=home, carrier=carrier))
    return sightings


def freshest_sighting(sightings: Iterable[CarrierSighting]) -> CarrierSighting | None:
    """The sighting with the highest carrier version (unreadable sorts low).

    Ties keep the FIRST sighting — deterministic given the
    :func:`discover_carriers` order (primary home first, detector order
    stable), so an equally-fresh carrier in the served home wins over a
    sibling-home one.
    """
    best: CarrierSighting | None = None
    best_key: tuple[int, ...] | None = None
    for item in sightings:
        key = _version_sort_key(item.carrier.version or "")
        if best_key is None or key > best_key:
            best, best_key = item, key
    return best


class CarrierVerdict(StrEnum):
    """Three-valued per-surface validator verdict (A1 redirect-refresh).

    ``deploy_self`` — no carrier owns the surface: the CLI's flat layer
    IS the owning channel (deploy/refresh locally as before).

    ``skip_fresh`` — a live carrier owns the surface AND is at least as
    new as this release: keep not writing the duplicate. This is the
    OLD ``skip`` semantics made honest — the carrier is fresh, there is
    nothing to refresh («не писать дубль» AND «нечего обновлять»).

    ``redirect_owner`` — a live carrier owns the surface but is OLDER
    than this release (or its manifest version is unreadable): «не
    писать дубль ≠ не обновлять» — the refresh belongs to the OWNING
    channel and is REPORTED with the exact command, never auto-executed
    in Phase 1 (the live write path refuses with the redirect report —
    exit code 3; auto-execution is a separate Phase 2 decision).
    """

    DEPLOY_SELF = "deploy_self"
    SKIP_FRESH = "skip_fresh"
    REDIRECT_OWNER = "redirect_owner"


def freshness_against(carrier_version: str | None, release_version: str) -> str:
    """Three-state freshness of a carrier version against the release line.

    ``fresh`` / ``stale`` — a proven same-scheme comparison
    (dotted-numeric). ``unknown`` — the carrier does not PROVE its
    version line: an unreadable manifest, or a CROSS-SCHEME version
    (verified live 2026-12-18: the hub marketplace plugin in the Copilot
    harness store carries its OWN product line, ``0.6.0``, distinct from
    the CLI release line ``6.x`` — a dotted compare across the schemes
    would manufacture a false «stale» forever). Consumers treat
    ``unknown`` as redirect_owner — never write beside a carrier whose
    freshness is unproven — while the report says «freshness unknown»
    and NEVER claims «older than the release».
    """
    if carrier_version is None:
        return "unknown"
    carrier_key = _version_sort_key(carrier_version)
    release_key = _version_sort_key(release_version)
    if carrier_key[0] <= 0 or release_key[0] <= 0:
        return "unknown"
    return "fresh" if carrier_key >= release_key else "stale"


def carrier_surface_verdict(carrier: PluginCarrier | None, release_version: str) -> CarrierVerdict:
    """Three-valued validator for one carrier-owned surface (A1, binding).

    No carrier → :attr:`CarrierVerdict.DEPLOY_SELF`. A carrier that
    cannot PROVE freshness (:meth:`freshness_against` — unreadable
    manifest or cross-scheme version line) fail-closes to
    :attr:`CarrierVerdict.REDIRECT_OWNER`: an unproven carrier never
    re-opens the vestige-mint window, and claiming ``skip_fresh``
    without evidence would lie about freshness. A proven-fresh carrier
    → :attr:`CarrierVerdict.SKIP_FRESH`; a proven-stale carrier →
    :attr:`CarrierVerdict.REDIRECT_OWNER`.
    """
    if carrier is None:
        return CarrierVerdict.DEPLOY_SELF
    if freshness_against(carrier.version, release_version) == "fresh":
        return CarrierVerdict.SKIP_FRESH
    return CarrierVerdict.REDIRECT_OWNER


#: Owning-channel command for the zcode harness cache carrier (A1
#: redirect report: the cache is refreshed by plugin-sync, never by the
#: CLI re-minting flat copies beside it).
ZCODE_CARRIER_REDIRECT_COMMAND = "plugin-sync install"

#: Owning-channel note for the synced plugin stores (vscode synced
#: customizations, the Copilot harness store): they are fed by the
#: agent-plugins hub release train — no local command refreshes them.
HUB_FACE_REDIRECT_NOTE = (
    "refresh via the agent-plugins hub release train "
    "(no local vesma command refreshes a synced plugin store)"
)


def owning_channel_command(sighting: CarrierSighting) -> str:
    """Exact owning-channel command for a carrier sighting (A1 report)."""
    if sighting.face == "zcode-cache":
        return ZCODE_CARRIER_REDIRECT_COMMAND
    return HUB_FACE_REDIRECT_NOTE


@dataclass(frozen=True)
class CarrierRedirect:
    """One ``redirect_owner`` row of the live-gate report (A1, Phase 1).

    The live setup/update path collects these instead of silently
    skipping a stale carrier's surface: the CLI layer prints the redirect
    report (which surface, which carrier where, which exact command
    refreshes it) and exits 3 — loud, never auto-executed.
    """

    target: str
    kind: str
    face: str
    carrier_version: str | None
    carrier_home: Path
    command: str


# ── Carrier-shadow fail-close (M-slice §3.C) ──────────────────────────────────

#: Store roots scanned per face for SHADOW candidates — the same roots the
#: detectors own, keyed by face (the ``detect`` surface names them per
#: face, design §3.C-3).
FACE_STORE_ROOTS: dict[str, tuple[str, ...]] = {
    "vscode": PLUGIN_CARRIER_STORE_ROOTS,
    "copilot-store": (COPILOT_STORE_ROOT,),
    "zcode-cache": (ZCODE_CARRIER_ROOT,),
}


@dataclass(frozen=True)
class CarrierShadow:
    """A home where carrier-like layout evidence exists but NO detector hit.

    The trap of the 2026-12-23 container-box incident class, generalised: the
    NEXT unknown hub layout the detectors cannot prove. The CLI refuses to
    deploy the flat layer blind beside it — the shadow signal carries the
    unrecognised store directories (``candidates``) and the stamped flat
    ``vesma-*`` copies already present (``stamped_flat``) so the report
    can name WHY the run stopped.
    """

    home: Path
    candidates: tuple[Path, ...]
    stamped_flat: tuple[Path, ...]


def face_shadow_candidates(home: Path, face: str) -> list[Path]:
    """Vesma-like directories under one face's roots with NO recognised manifest.

    Same bounded scan discipline as the detectors (:data:`PLUGIN_CARRIER_MAX
    _DEPTH`, early-skip on unreadable subtrees, pure filesystem). A
    directory whose carrier verdict the detectors CAN prove is not a
    shadow; an empty store root has no candidates — the predicate needs
    vesma-like directories, never a bare existing root (§3.C-2, so a
    clean CLI-only machine with an empty leftover dir keeps the old
    deploy_self behavior).
    """
    found: list[Path] = []
    for rel in FACE_STORE_ROOTS.get(face, ()):
        root = home / rel
        if not root.is_dir():
            continue
        stack: list[tuple[Path, int]] = [(root, 0)]
        while stack:
            directory, depth = stack.pop()
            try:
                children = sorted(directory.iterdir())
            except OSError:
                continue
            for child in children:
                if not child.is_dir():
                    continue
                if _is_carrier_dir_name(child.name) and (
                    _carrier_in_directory(child, tail_requires_payload=(face == "copilot-store"))
                    is None
                ):
                    found.append(child)
                    continue
                if depth + 1 < PLUGIN_CARRIER_MAX_DEPTH:
                    stack.append((child, depth + 1))
    return found


def carrier_shadow_signal(primary: Path | None = None) -> CarrierShadow | None:
    """The §3.C-1 fail-close predicate (read-only, machine-scoped).

    Fires only when ALL hold: no detector and no present registry claim
    proved a carrier anywhere on the probe (otherwise the normal
    three-valued verdict path owns the surface), at least one store root
    hosts a vesma-like directory WITHOUT a recognised manifest, and the
    home's flat skills surfaces carry stamped ``vesma-*`` copies. The
    conjunction is the §3.C-2 false-positive defence: an empty or absent
    store root, or a machine without stamped leftovers, is not a shadow.
    """
    home = primary if primary is not None else Path.home()
    if discover_carriers(home):
        return None
    candidates = [c for face in FACE_STORE_ROOTS for c in face_shadow_candidates(home, face)]
    if not candidates:
        return None
    stamped: list[Path] = []
    for _label, surface in flat_skill_surfaces(home):
        if not surface.is_dir():
            continue
        try:
            entries = sorted(surface.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(VESMA_SKILL_PREFIX) and (
                IntegrationManager._entry_is_stamped_vesma(entry)
            ):
                stamped.append(entry)
    if not stamped:
        return None
    return CarrierShadow(home=home, candidates=tuple(candidates), stamped_flat=tuple(stamped))


# ── Surface collisions: private canonical over shared-generic (§owner 23.12) ──

#: Flat surfaces whose CANONICAL owner is a plugin carrier, keyed by the
#: ``~``-relative surface with the faces owning it. Mirrors
#: ``vesma.cli.healer.HEALABLE_SURFACES`` (the Phase 2 ownership table) —
#: pinned equal by the M-slice tests; the healer module cannot be imported
#: here (it imports this one).
#:
#: The owner word of 2026-12-23 («частное над общим»): a harness-private
#: surface (the plugin carrier stores, the pi skills dir, the zcode cache)
#: is canonical; the shared-generic layer (``~/.agents/skills`` et al.) is
#: a fallback for harnesses WITHOUT a carrier. One name living on both —
#: a defect state: the private layer wins and the generic copy shadows it.
#: The heal class is prune-with-backup (MOVE, recoverable); the detector
#: must SEE and SAY the collision, and no prescription may route it
#: through ``update`` on the generic layer (that worsens the masking).
COLLISION_SURFACES: dict[str, frozenset[str]] = {
    "~/.agents/skills": ALL_CARRIER_FACES,
    "~/.copilot/skills": frozenset({"vscode", "copilot-store"}),
    "~/.zcode/skills": frozenset({"zcode-cache"}),
}

#: The agents-class twin of :data:`COLLISION_SURFACES` (HIM wave
#: 2026-12-24): flat ``agents`` deploy surfaces whose canonical owner is
#: an agents-bundling plugin carrier. A deliberately SEPARATE table — the
#: skills-class drift pin against ``vesma.cli.healer.HEALABLE_SURFACES``
#: (the Phase 2 ownership table, mirrored byte-for-byte) stays stable,
#: and the agents class heals through ``integration prune`` (carrier-
#: gated, see :meth:`IntegrationManager.prune_flat_skill_surfaces`), not
#: through the healer legs. Flat stamped copies beside a live carrier
#: that bundles the agents payload = DUPLICATE (the carrier also SHADOWS
#: them); the remedy row names the prune mover, never ``update``.
COLLISION_AGENT_SURFACES: dict[str, frozenset[str]] = {
    "~/.zcode/agents": AGENTS_CARRIER_FACES,
}


@dataclass(frozen=True)
class SurfaceCollision:
    """One generic surface shadowing (or masked by) a private carrier layer."""

    #: The generic surface directory (under the probed home).
    surface: Path
    #: Registry label of the surface's owning target (``agents``, ``copilot`` …).
    label: str
    #: The carrier face that canonically owns the surface.
    face: str
    #: Home the owning carrier sighting lives in.
    carrier_home: Path
    #: Skill names present on BOTH layers (sorted, capped by the report).
    names: tuple[str, ...]
    #: Artefact class of the collision: ``"skills"`` (the M-slice class)
    #: or ``"agents"`` (the carrier-first agents class, HIM wave
    #: 2026-12-24). Report surfaces print it so an agents row is never
    #: mistaken for a skills row.
    kind: str = "skills"


def _payload_skill_names(sighting: CarrierSighting) -> set[str]:
    """Entry names of the carrier's own skills payload directory.

    Empty for a hollow-presence carrier whose payload dir is absent — no
    provable private layer, so no collision may be claimed. A
    registry-synthesised sighting keeps its root on the claimed install
    path, so its payload (when the hub really laid it out) counts.
    """
    skills = carrier_skills_payload_dir(sighting.carrier) / "skills"
    try:
        return {child.name for child in skills.iterdir() if child.is_dir() or child.is_file()}
    except OSError:
        return set()


def _payload_agent_names(sighting: CarrierSighting) -> set[str]:
    """Entry names of the carrier's own agents payload directory.

    The agents twin of :func:`_payload_skill_names` — flat ``<name>.md``
    entries (the payload ships agents flat, never nested). Empty when the
    carrier bundles no provable agents layer, which also disarms the
    agents collision class for that sighting: nothing private to shadow.
    """
    agents = carrier_agents_payload_dir(sighting.carrier)
    try:
        return {
            child.name
            for child in agents.iterdir()
            if child.is_file() and child.suffix.lower() == ".md"
        }
    except OSError:
        return set()


def surface_collisions(primary: Path | None = None) -> list[SurfaceCollision]:
    """The §owner collision verdicts for one home (read-only).

    A collision is reported only when a carrier IS proven (private layer
    canonical and present) AND the generic surface holds a STAMPED
    ``vesma-*`` entry whose name the carrier payload also carries — an
    unstamped generic-only skill is user property, and with NO carrier
    the generic layer is the legitimate owning surface (no collision,
    design pin (b)). The same predicate per artefact class: the skills
    table compares against the carrier's ``skills/`` payload, the agents
    table (:data:`COLLISION_AGENT_SURFACES`) against its ``agents/``
    payload, so a carrier that predates the agents payload fix yields no
    agents rows and the flat layer stays the legitimate surface. One row
    per (surface, owning face) pair; deterministic order (skills table
    first in :data:`COLLISION_SURFACES` order, then the agents table in
    :data:`COLLISION_AGENT_SURFACES` order, each in CARRIER_DETECTORS
    face order).
    """
    home = primary if primary is not None else Path.home()
    sightings = discover_carriers(home)
    if not sightings:
        return []
    detector_faces = [face for face, _ in CARRIER_DETECTORS]
    tables: tuple[
        tuple[str, dict[str, frozenset[str]], Callable[[CarrierSighting], set[str]]], ...
    ] = (
        ("skills", COLLISION_SURFACES, _payload_skill_names),
        ("agents", COLLISION_AGENT_SURFACES, _payload_agent_names),
    )
    collisions: list[SurfaceCollision] = []
    for kind, table, payload_names in tables:
        for rel, owners in table.items():
            surface = _expand(rel, home)
            if not surface.is_dir():
                continue
            try:
                entries = sorted(surface.iterdir())
            except OSError:
                continue
            generic: dict[str, Path] = {}
            for entry in entries:
                if not entry.name.startswith(VESMA_SKILL_PREFIX):
                    continue
                if IntegrationManager._entry_is_stamped_vesma(entry):
                    generic[entry.name] = entry
            if not generic:
                continue
            for face in detector_faces:
                if face not in owners:
                    continue
                for sighting in sightings:
                    if sighting.face != face:
                        continue
                    shared = sorted(set(generic) & payload_names(sighting))
                    if shared:
                        collisions.append(
                            SurfaceCollision(
                                surface=surface,
                                label=rel,
                                face=face,
                                carrier_home=sighting.home,
                                names=tuple(shared),
                                kind=kind,
                            )
                        )
    return collisions


class ArtefactKind(StrEnum):
    """Logical kind of an integration artefact — maps to a deploy key."""

    INSTRUCTIONS = "instructions"
    SKILLS = "skills"
    #: Sub-agent definition files (``vesma-curator``, ``vesma-processor``) —
    #: the pack's own memory-curation agents (pack independence, card
    #: 4681565d). Deployed FLAT as ``<agents-dir>/<name>.md`` — the native
    #: user-level agent-file surface of the target harness (zcode reads
    #: ``~/.zcode/agents/*.md``); never nested-rewritten (unlike skills) and
    #: never block-injected (unlike ``agents_md``). Stamped like every other
    #: markdown artefact, so verify/uninstall ownership stays uniform.
    #: Carrier-first (HIM wave 2026-12-24, doctrine «частное над общим»,
    #: card b192f6c9): the flat surface is the FALLBACK channel — under a
    #: live plugin carrier that bundles the agents payload the deploy leg
    #: is skipped, stamped flat copies are swept, and the collision class
    #: reports them (:meth:`IntegrationManager._carrier_owns_agents`).
    AGENTS = "agents"
    PROMPTS = "prompts"
    EXTENSION = "extensions"
    #: Canon JSON Schemas, deployed BYTE-IDENTICAL (no inline stamp —
    #: schema validators require valid JSON). Ownership lives in the
    #: stamped sidecar manifest (``SCHEMAS_MANIFEST_NAME``) written next
    #: to the files; the deploy-map value is the schemas directory.
    SCHEMAS = "schemas"
    #: Always-on behavioral pack injected as a stamped block INTO a shared
    #: user-owned ``AGENTS.md``-standard file. The deploy-map value is the
    #: FILE to inject into (not a directory) — handled by dedicated block
    #: logic, never by the file-copy path.
    AGENTS_MD = "agents_md"


class DeployStatus(StrEnum):
    """Per-file outcome of a deploy/verify/update operation."""

    DEPLOYED = "deployed"
    UPDATED = "updated"
    CURRENT = "current"
    STALE = "stale"
    MISSING = "missing"
    SKIPPED = "skipped"


#: Sentinel ``source`` for verify results that refer to a stamped (ours)
#: file no longer part of the shipped pack — the ORPHAN class doctor's HIM
#: section classifies separately from in-pack staleness: ``integration
#: update`` REMOVES orphans for the detected targets it processes (verify
#: and the orphan-removal leg scan the same destinations; the leg has been
#: present since the v6.23.1 tree, live-verified 2026-12-18), so the
#: prescription names update with its scope; surfaces of UNDETECTED
#: targets stay unreachable by update until the Phase 2 heal
#: (archcom 2026-12-18, HIM Phase 0).
NOT_IN_PACK_SOURCE = Path("<not-in-pack>")


# ── Flat skills surfaces (M-slice §3.D table) ────────────────────────────────

#: ``~``-relative surfaces whose skills deployment the CLI RETIRED but
#: whose stamped leftovers still live on this machine — the amendment-A2
#: copilot case. The prune table = every ``deploy_map[kind=skills]``
#: surface of the shipped registry PLUS these (design §3.D: table-driven,
#: no hardcoded strings at the call sites).
LEGACY_FLAT_SKILL_SURFACES: tuple[str, ...] = ("~/.copilot/skills",)


def flat_skill_surfaces(home: Path, cfg: TargetsConfig | None = None) -> list[tuple[str, Path]]:
    """The flat-skills prune/heal table for one home (registry-derived).

    Every target the shipped ``targets.yaml`` deploys SKILLS to, in
    registry order, then the retired-but-still-populated legacy surfaces
    (:data:`LEGACY_FLAT_SKILL_SURFACES`) that no deploy map names any
    more. Paths expand against the GIVEN home (``--home`` discipline):
    the table says WHAT surfaces exist on the machine, never where the
    process ``$HOME`` points. Duplicate destinations collapse (one row
    per distinct path).
    """
    cfg = cfg if cfg is not None else load_targets(home=home)
    surfaces: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for target in cfg.targets:
        dest = target.deploy_map.get(ArtefactKind.SKILLS.value)
        if dest is None or dest in seen:
            continue
        seen.add(dest)
        surfaces.append((target.name, dest))
    for rel in LEGACY_FLAT_SKILL_SURFACES:
        dest = _expand(rel, home)
        if dest in seen:
            continue
        seen.add(dest)
        surfaces.append((f"{dest.parent.name}-legacy", dest))
    return surfaces


def flat_agent_surfaces(home: Path, cfg: TargetsConfig | None = None) -> list[tuple[str, Path]]:
    """The flat-AGENTS prune table for one home (registry-derived).

    Every target the shipped ``targets.yaml`` deploys AGENTS to, in
    registry order; duplicate destinations collapse (one row per distinct
    path). Unlike the skills table this one has no LEGACY additions —
    and it is pruned ONLY under a live agents-bundling carrier (the gate
    lives at :meth:`IntegrationManager.prune_flat_skill_surfaces`):
    without the private layer the flat agent files are the legitimate
    fallback surface (the hub payload fix is not guaranteed to be in the
    market), never a prune victim.
    """
    cfg = cfg if cfg is not None else load_targets(home=home)
    surfaces: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for target in cfg.targets:
        dest = target.deploy_map.get(ArtefactKind.AGENTS.value)
        if dest is None or dest in seen:
            continue
        seen.add(dest)
        surfaces.append((target.name, dest))
    return surfaces


# ── Plugin agents surface probe (doctor/detect; owner word 2026-12-24) ────────

#: The incident this probe exists for (owner word 2026-12-24): the harness
#: failed to attach the plugin's MCP server and silently DROPPED the pack's
#: plugin-carried subagents (their ``tools:`` lists reference only
#: ``mcp__plugin_<plugin>_<server>__*`` names), while the skills stayed
#: visible — the failure class was invisible to every doctor check until a
#: session actually tried to spawn an agent. Five row classes close it:
#: static binding (carrier + payload + manifest ``agents`` declaration),
#: profile resolvability (agent tool servers vs the plugin's OWN
#: ``mcp.json``), the dynamic injector plane (read-only GET, connector-shim
#: probe logic REPRODUCED — foreign scripts are never executed), the
#: flat-fallback state (payload-conditional pin, 6.24.0), and the honest
#: heal boundary (only the FILE leg is ours to heal; a down plane is a
#: service/session matter, never a config edit).

#: How long one injector-plane GET may take (the connector shim's own
#: ``--max-time 3`` contract; the probe reproduces the logic, not the
#: script). A slower answer reads as unreachable.
AGENT_PLANE_PROBE_TIMEOUT_S = 3.0

#: The house token file the connector shim falls back to when the harness
#: userConfig token is empty (the shim ships this exact path; the rotating
#: token lives there, mounted per-machine). VALUE NEVER LOGGED — the probe
#: reads it into memory only to build one Authorization header.
HOUSE_TOKEN_SECRET_PATH = Path("/var/home/abyss/.secrets/vesma_proxy_listener_zcode.secret")

#: Environment override for the house token path (machine topology is
#: configuration, not a hardcoded path list — same discipline as
#: :data:`CARRIER_EXTRA_HOMES_ENV`).
HOUSE_TOKEN_SECRET_ENV = "VESMA_HOUSE_TOKEN_SECRET"  # nosec B105 - environment variable NAME, not a credential

#: A token file larger than this is not a token file — skip rather than
#: read garbage into memory (the same cheap-bound discipline as
#: :data:`REGISTRY_MAX_BYTES`).
HOUSE_TOKEN_MAX_BYTES = 4096

#: Hosts the token may travel to. Mirrors the connector shim's C2 loopback
#: guard verbatim: a non-loopback probe URL never receives the token.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: Server-namespace lead of a plugin-carried MCP tool name
#: (``mcp__plugin_<plugin>_<server>__<tool>``) — the composite before the
#: double underscore is ``<plugin>_<server>``.
PLUGIN_TOOL_NAMESPACE = "mcp__plugin_"

#: YAML frontmatter splitter for payload agent files (``---`` fenced body).
AGENT_FRONTMATTER_RE = re.compile(
    r"\A---\s*\r?\n(?P<body>.*?)\r?\n?---\s*(?:\r?\n|\Z)",
    re.DOTALL,
)


class AgentsSurfaceState(StrEnum):
    """Per-face verdict on the agents surface (detect ``agents=`` token).

    ``bundled`` — a live carrier provably ships ``agents/*.md`` and no
    stamped flat copies sit beside it (the carrier-first target state).
    ``duplicate`` — the bundle AND stamped flat copies (the prune class).
    ``fallback`` — no bundle proof, but the flat layer is deployed (the
    legitimate pre-fix state). ``missing`` — no bundle AND no flat layer:
    the REQUIRED fallback is absent (the FAIL class — this machine has no
    working agents channel at all). ``absent`` — nothing to probe on this
    face (no carrier, no flat directory, or a non-owning face without a
    bundle) — neutral SKIP, never a defect by itself.
    """

    BUNDLED = "bundled"
    FALLBACK = "fallback"
    MISSING = "missing"
    DUPLICATE = "duplicate"
    ABSENT = "absent"


class PlaneState(StrEnum):
    """Injector-plane verdict (detect ``plane=`` token)."""

    ALIVE = "alive"
    UNREACHABLE = "unreachable"
    NOT_PROBED = "not-probed"


@dataclass(frozen=True)
class PlaneProbe:
    """One plane-probe outcome: verdict + the status code + latency.

    Only the code and the latency ever reach a report — the token value
    is consumed building the header and never stored.
    """

    state: PlaneState
    #: HTTP status, 0 when the request never got an answer (timeout,
    #: connection refused, DNS).
    code: int = 0
    latency_ms: int = 0


@dataclass(frozen=True)
class AgentProfile:
    """One payload agent's frontmatter, with its server-resolution verdict.

    ``missing_servers`` names the server tokens the agent's plugin-form
    tools reference but the plugin's own ``mcp.json`` does not declare —
    today this class is invisible until a harness session refuses the
    spawn. ``bare_tools`` lists ``mcp__vesma__``-form names: valid only
    under a manual config registration, refused under a plugin deployment
    (the deploy leg rewrites them — a payload that still carries the bare
    form is a hub packaging bug). ``parse_error`` is non-empty when the
    frontmatter could not be read at all.
    """

    name: str
    tools: tuple[str, ...] = ()
    missing_servers: tuple[str, ...] = ()
    bare_tools: tuple[str, ...] = ()
    parse_error: str = ""

    @property
    def resolvable(self) -> bool:
        return not (self.missing_servers or self.bare_tools or self.parse_error)


@dataclass(frozen=True)
class AgentsFaceReport:
    """One face's agents-surface report row (the probe's atomic output)."""

    #: Detector face the row is keyed on (``zcode-cache``, ``vscode`` …).
    face: str
    #: The home the FLAT surface was expanded under (the served ``--home``).
    home: Path
    state: AgentsSurfaceState
    #: The freshest carrier sighting for this face, when any.
    carrier: PluginCarrier | None
    #: Whether the manifest declares an ``agents`` payload (static binding;
    #: the BUNDLE PROOF stays the layout fact — a missing declaration with
    #: a present payload is a hub packaging nit, not a verdict flip).
    declares_agents: bool
    profiles: tuple[AgentProfile, ...]
    #: The flat fallback directory probed for this face (owning faces only).
    flat_dir: Path | None
    #: Stamped ``vesma-*`` entries found on the flat surface.
    flat_stamped: tuple[str, ...]
    plane: PlaneProbe = PlaneProbe(state=PlaneState.NOT_PROBED)
    #: The file-leg repair recipe for the row's state (empty when neutral).
    recipe: str = ""

    @property
    def unresolvable(self) -> int:
        """Profiles whose tool servers the plugin cannot resolve."""
        return sum(1 for profile in self.profiles if not profile.resolvable)


def carrier_manifest_path(carrier: PluginCarrier) -> Path | None:
    """Locate the carrier's own ``plugin.json`` (payload first, then root).

    The versioned zcode-cache layout keeps the manifest in the WINNING
    version dir (:func:`_select_version_child_carrier` pins ``payload``),
    the flat layouts keep it in the carrier root — probing the payload
    root covers both (:func:`carrier_skills_payload_dir`). ``None`` for a
    hollow-presence carrier.
    """
    located = _manifest_in_dir(carrier_skills_payload_dir(carrier))
    return located[0] if located is not None else None


def _carrier_json_field(carrier: PluginCarrier, filename: str) -> dict[str, Any]:
    """Parse a JSON file beside the carrier manifest, fail-soft.

    Bounded by :data:`REGISTRY_MAX_BYTES` (same third-party-JSON posture
    as the registry probe): unreadable, oversized or non-mapping content
    yields an empty dict, never an exception.
    """
    manifest = carrier_manifest_path(carrier)
    if manifest is None:
        return {}
    path = manifest.parent / filename
    try:
        if path.stat().st_size > REGISTRY_MAX_BYTES:
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def carrier_declares_agents(carrier: PluginCarrier) -> bool:
    """Whether the plugin manifest declares an ``agents`` payload dir.

    The static-binding row (probe class 1): the hub payload fix declares
    ``"agents": "./agents"`` in ``plugin.json``. A missing declaration is
    reported, never verdict-flipping — the bundle proof is the directory
    layout, not the claim (the same honesty rule as
    :func:`carrier_bundles_agents`).
    """
    manifest = carrier_manifest_path(carrier)
    if manifest is None:
        return False
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and "agents" in payload


def carrier_mcp_server_names(carrier: PluginCarrier) -> tuple[str, ...]:
    """MCP server names the plugin ITSELF declares (sorted, deduplicated).

    ``mcp.json`` (``mcpServers`` keys) is the primary source; the
    manifest's own ``mcpServers`` map is the fallback — a profile whose
    plugin-form tools reference anything outside this set is the
    unresolvable-profile class (probe class 2).
    """
    servers: set[str] = set()
    mcp_json = _carrier_json_field(carrier, "mcp.json")
    block = mcp_json.get("mcpServers")
    if isinstance(block, dict):
        servers.update(key for key in block if isinstance(key, str))
    manifest = carrier_manifest_path(carrier)
    if manifest is not None:
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
        if isinstance(payload, dict) and isinstance(payload.get("mcpServers"), dict):
            servers.update(key for key in payload["mcpServers"] if isinstance(key, str))
    return tuple(sorted(servers))


def carrier_connector_shim(carrier: PluginCarrier) -> Path | None:
    """The connector shim inside the payload (``mcp/*.sh``), when any.

    Presence gate for the dynamic plane probe (probe class 3): the probe
    REPRODUCES the shim's GET logic — the script itself is never executed
    (running foreign executables is not a read-only doctor's business).
    """
    mcp_dir = carrier_skills_payload_dir(carrier) / "mcp"
    try:
        for child in sorted(mcp_dir.iterdir()):
            if child.is_file() and child.suffix == ".sh":
                return child
    except OSError:
        return None
    return None


def carrier_default_mcp_url(carrier: PluginCarrier) -> str | None:
    """The default MCP endpoint the plugin manifest ships (``userConfig``).

    ``plugin.json`` → ``userConfig.vesmaUrl.default`` (the connector's
    ``VESMA_URL`` fallback chain starts here). ``None`` when the manifest
    carries no default — the plane is then not probed (no guesswork).
    """
    manifest = carrier_manifest_path(carrier)
    if manifest is None:
        return None
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    user_config = payload.get("userConfig")
    if not isinstance(user_config, dict):
        return None
    entry = user_config.get("vesmaUrl")
    if not isinstance(entry, dict):
        return None
    default = entry.get("default")
    return default if isinstance(default, str) and default else None


def _house_token_path() -> Path:
    """The house token file for this machine (env override, then default)."""
    override = os.environ.get(HOUSE_TOKEN_SECRET_ENV)
    return Path(override) if override else HOUSE_TOKEN_SECRET_PATH


def _read_house_token(path: Path) -> str | None:
    """Read the house token into memory (never logged, never echoed).

    ``None`` when the file is absent, unreadable or implausibly large —
    the probe then runs unauthenticated (the connector's own fallback
    order: the plane answers 401/403 either way, which still proves it
    alive).
    """
    try:
        if path.stat().st_size > HOUSE_TOKEN_MAX_BYTES:
            return None
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def probe_injector_plane(
    url: str,
    *,
    timeout: float = AGENT_PLANE_PROBE_TIMEOUT_S,
    token_path: Path | None = None,
) -> PlaneProbe:
    """One read-only GET against the injector plane (connector-shim logic).

    Reproduces the shim's ``probe()`` verbatim — a GET with an optional
    Bearer header, a hard timeout, and the alive set ``{200, 401, 403}``:
    an auth rejection still proves the plane is answering. The token is
    attached ONLY to loopback URLs (the shim's C2 exfiltration guard).
    Failures read ``code=0`` (timeout / refused) → ``unreachable`` — the
    FAIL class where restarting the harness session will NOT help.
    """
    try:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
    except ValueError:  # malformed authority (e.g. a bad IPv6 literal)
        return PlaneProbe(state=PlaneState.NOT_PROBED)
    if parsed.scheme not in {"http", "https"} or not hostname:
        return PlaneProbe(state=PlaneState.NOT_PROBED)
    # curl (the shim's probe) always sends ``Accept: */*`` — without it an
    # MCP endpoint answers 406 Not Acceptable and every verdict would be a
    # false «unreachable». Same headers, same verdicts.
    headers: dict[str, str] = {"Accept": "*/*"}
    if hostname in _LOOPBACK_HOSTS:
        token = _read_house_token(token_path if token_path is not None else _house_token_path())
        if token:
            headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310 - read-only probe GET, URL from the carrier manifest, loopback-gated token attach, 3s cap
            code = int(response.status)
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
    except (urllib.error.URLError, OSError, ValueError):
        latency = int((time.monotonic() - started) * 1000)
        return PlaneProbe(state=PlaneState.UNREACHABLE, code=0, latency_ms=latency)
    latency = int((time.monotonic() - started) * 1000)
    state = PlaneState.ALIVE if code in (200, 401, 403) else PlaneState.UNREACHABLE
    return PlaneProbe(state=state, code=code, latency_ms=latency)


def parse_agent_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    """Parse a payload agent's YAML frontmatter, fail-soft.

    Returns ``(metadata, "")`` on success and ``({}, reason)`` when the
    file is unreadable, has no ``---`` fence, or the YAML body is not a
    mapping — a corrupt agent file is a REPORT row, never a crash.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {}, f"unreadable: {exc}"
    match = AGENT_FRONTMATTER_RE.match(text)
    if match is None:
        return {}, "no YAML frontmatter"
    try:
        data = yaml.safe_load(match.group("body"))
    except yaml.YAMLError as exc:
        return {}, f"frontmatter parse failed: {exc}"
    if not isinstance(data, dict):
        return {}, "frontmatter is not a mapping"
    return data, ""


def _missing_server_token(tool: str, plugin_name: str, declared: frozenset[str]) -> str:
    """The server token a plugin-form tool implies, when it is not declared.

    ``mcp__plugin_<plugin>_<server>__<tool>`` resolves when ``<server>``
    is one of the plugin's own ``mcpServers`` keys; the returned token is
    what the profile references INSTEAD (named in the report row).
    """
    composite = tool[len(PLUGIN_TOOL_NAMESPACE) :].split("__", 1)[0]
    for server in declared:
        if composite == f"{plugin_name}_{server}":
            return ""
    prefix = f"{plugin_name}_"
    tail = composite[len(prefix) :] if composite.startswith(prefix) else composite
    return tail or composite


def agent_profile(
    path: Path, *, plugin_name: str, declared_servers: frozenset[str]
) -> AgentProfile:
    """Resolve one payload agent file against the plugin's own servers."""
    data, error = parse_agent_frontmatter(path)
    if error:
        return AgentProfile(name=path.stem, parse_error=error)
    name = data.get("name")
    name = str(name) if isinstance(name, str) and name else path.stem
    raw_tools = data.get("tools")
    if isinstance(raw_tools, str):
        tools: list[str] = [raw_tools]
    elif isinstance(raw_tools, list):
        tools = [str(tool) for tool in raw_tools if isinstance(tool, str)]
    else:
        tools = []
    missing: list[str] = []
    bare: list[str] = []
    for tool in tools:
        if tool.startswith(PLUGIN_TOOL_NAMESPACE):
            token = _missing_server_token(tool, plugin_name, declared_servers)
            if token and token not in missing:
                missing.append(token)
        elif tool.startswith(BARE_TOOL_PREFIX):
            # Bare server spelling: unresolvable under a plugin deployment
            # (the harness refuses the spawn; deploy rewrites these). The
            # referenced server is the bare prefix itself — not the tail.
            if BARE_TOOL_SERVER not in missing:
                missing.append(BARE_TOOL_SERVER)
            bare.append(tool)
    return AgentProfile(
        name=name,
        tools=tuple(tools),
        missing_servers=tuple(missing),
        bare_tools=tuple(bare),
    )


def payload_agent_profiles(sighting: CarrierSighting) -> tuple[AgentProfile, ...]:
    """Resolve EVERY payload agent of one sighting against its own plugin.

    The plugin name and the declared server set come from the sighting's
    own manifest/``mcp.json`` — a face whose manifest is unreadable has
    no declared servers, so every plugin-form tool it ships reads as
    unresolvable (the honest extreme of the class).
    """
    if not carrier_bundles_agents(sighting.carrier):
        return ()
    agents = carrier_agents_payload_dir(sighting.carrier)
    manifest = carrier_manifest_path(sighting.carrier)
    plugin_name = PLUGIN_CARRIER_DIR_NAME
    if manifest is not None:
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("name"), str):
                plugin_name = payload["name"]
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
    declared = frozenset(carrier_mcp_server_names(sighting.carrier))
    try:
        files = sorted(child for child in agents.iterdir() if child.is_file())
    except OSError:
        return ()
    return tuple(
        agent_profile(child, plugin_name=plugin_name, declared_servers=declared)
        for child in files
        if child.suffix.lower() == ".md"
    )


def _face_agents_flat_surfaces(face: str, home: Path) -> list[Path]:
    """The flat fallback directories this face owns (table inversion).

    :data:`COLLISION_AGENT_SURFACES` maps each flat agents surface to its
    owning carrier faces — inverting it keeps this probe table-driven:
    a new owning face joins the probe by editing that table, never this
    function.
    """
    return [
        _expand(rel, home) for rel, owners in COLLISION_AGENT_SURFACES.items() if face in owners
    ]


def _stamped_vesma_agent_names(surface: Path) -> tuple[str, ...]:
    """Stamped ``vesma-*`` entry names on a flat agents surface.

    The same ownership predicate as the collision scan (prefix + a valid
    current-generation stamp somewhere inside; unstamped names are user
    property) — so a reported fallback/duplicate state and the collision
    rows can never disagree about what is ours.
    """
    try:
        entries = sorted(surface.iterdir())
    except OSError:
        return ()
    return tuple(
        entry.name
        for entry in entries
        if entry.name.startswith(VESMA_SKILL_PREFIX)
        and IntegrationManager._entry_is_stamped_vesma(entry)
    )


def agents_face_report(
    face: str,
    home: Path,
    sightings: list[CarrierSighting] | None = None,
    *,
    probe_plane: bool = True,
    fallback_targets: dict[Path, str] | None = None,
) -> AgentsFaceReport:
    """One face's agents-surface verdict (all five row classes at once).

    State machine (owning faces — :data:`AGENTS_CARRIER_FACES`): a
    bundling carrier wins the surface, stamped flat copies beside it are
    the DUPLICATE class; without the bundle proof the flat layer is the
    REQUIRED fallback (present → ``fallback``, absent → ``missing``,
    the FAIL class). Non-owning faces carry no fallback contract — a
    carrier without the agents payload reads ``absent`` (the hub payload
    fix rides its own train), never ``missing``. The plane is probed only
    when the carrier ships both a connector shim and a default URL.
    """
    if sightings is None:
        sightings = discover_carriers(home)
    face_hits = [s for s in sightings if s.face == face]
    sighting = freshest_sighting(face_hits)
    carrier = sighting.carrier if sighting is not None else None
    owning = face in AGENTS_CARRIER_FACES
    flat_dirs = _face_agents_flat_surfaces(face, home)
    flat_dir = flat_dirs[0] if flat_dirs else None
    flat_names = tuple(name for dir_ in flat_dirs for name in _stamped_vesma_agent_names(dir_))
    flat_exists = any(dir_.is_dir() for dir_ in flat_dirs)
    bundles = carrier is not None and carrier_bundles_agents(carrier)
    probe = PlaneProbe(state=PlaneState.NOT_PROBED)
    if probe_plane and carrier is not None:
        url = carrier_default_mcp_url(carrier)
        if url and carrier_connector_shim(carrier) is not None:
            probe = probe_injector_plane(url)
    if not owning:
        state = AgentsSurfaceState.BUNDLED if bundles else AgentsSurfaceState.ABSENT
    elif bundles:
        state = AgentsSurfaceState.DUPLICATE if flat_names else AgentsSurfaceState.BUNDLED
    elif flat_names:
        state = AgentsSurfaceState.FALLBACK
    elif flat_exists or sighting is not None:
        # The harness is (or was) served here — the fallback is REQUIRED.
        state = AgentsSurfaceState.MISSING
    else:
        state = AgentsSurfaceState.ABSENT
    recipe = ""
    if state is AgentsSurfaceState.MISSING:
        target = (fallback_targets or {}).get(flat_dir) if flat_dir is not None else None
        recipe = (
            f"`vesma integration update --target {target}` redeploys the flat fallback"
            if target
            else "`vesma integration update` redeploys the flat fallback"
        )
    elif state is AgentsSurfaceState.DUPLICATE:
        recipe = f"`vesma integration prune --home {home}` relocates the stamped copies"
    return AgentsFaceReport(
        face=face,
        home=home,
        state=state,
        carrier=carrier,
        declares_agents=carrier is not None and carrier_declares_agents(carrier),
        profiles=payload_agent_profiles(sighting) if sighting is not None else (),
        flat_dir=flat_dir,
        flat_stamped=flat_names,
        plane=probe,
        recipe=recipe,
    )


def agents_surface_report(
    home: Path | None = None, *, probe_plane: bool = True
) -> list[AgentsFaceReport]:
    """The per-face agents-surface probe for one home (doctor + detect).

    One row per face that has a sighting, plus the owning faces
    (:data:`AGENTS_CARRIER_FACES`) even without one — a vanished carrier
    on the owning face is exactly the incident class. Deterministic
    order (:data:`CARRIER_DETECTORS` order). Read-only; the only network
    touch is the bounded plane GET (off with ``probe_plane=False``).
    """
    served = home if home is not None else Path.home()
    sightings = discover_carriers(served)
    fallback_targets: dict[Path, str] = {}
    try:
        for target_name, dest in flat_agent_surfaces(served):
            fallback_targets.setdefault(dest, target_name)
    except Exception:  # registry trouble must not kill the probe
        logger.debug("agents surface probe: flat table unavailable", exc_info=True)
    reports: list[AgentsFaceReport] = []
    for face, _detector in CARRIER_DETECTORS:
        face_hits = [s for s in sightings if s.face == face]
        if face_hits or face in AGENTS_CARRIER_FACES:
            reports.append(
                agents_face_report(
                    face,
                    served,
                    sightings=sightings,
                    probe_plane=probe_plane,
                    fallback_targets=fallback_targets,
                )
            )
    return reports


# ── Pack-root resolution ─────────────────────────────────────────────────────


def _resolve_pack_targets() -> Path:
    """Find the shipped ``targets.yaml`` across install layouts.

    Tries the source-tree path first (editable installs / repo checkout),
    then falls back to the installed-package location via
    ``importlib.resources`` (wheels that ship ``vesma/integrations/``).
    """
    # 1. Source-tree layout: src/vesma/cli/integration.py → up 4 levels.
    source_candidate = (
        Path(__file__).resolve().parent.parent.parent.parent / "integrations" / "targets.yaml"
    )
    if source_candidate.is_file():
        return source_candidate

    # 2. Installed-package layout via importlib.resources.
    try:
        from importlib.resources import files

        pack_targets = files("vesma") / "integrations" / "targets.yaml"
        if pack_targets.is_file():
            return Path(str(pack_targets))
    except (ImportError, ModuleNotFoundError, FileNotFoundError):
        pass

    # 3. Upward search for an integrations/ sibling of any parent.
    here = Path(__file__).resolve()
    for parent in here.parents:
        maybe = parent / "integrations" / "targets.yaml"
        if maybe.is_file():
            return maybe

    # 4. Last resort: CWD (used in tests).
    return Path.cwd() / "integrations" / "targets.yaml"


# ── Config model ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Target:
    """A single harness target (e.g. ``copilot``, ``cursor``)."""

    name: str
    detect_paths: tuple[Path, ...]
    deploy_map: dict[str, Path]
    format: str = "copy"
    #: ``nested`` stores each skill as ``<skills-dir>/<name>/SKILL.md``
    #: instead of the flat ``<name>.md`` pack layout (zcode, agents).
    layout: str = "flat"
    #: Memory-switch precedence mode (ADR-0034 MS-0). Default
    #: ``overlay+mirror`` (the only enforced mode); ``replace`` / ``off``
    #: are recognized-but-not-yet-enforced values that arrive with MS-1.
    precedence: str = DEFAULT_PRECEDENCE
    #: Config file to register the MCP server in (JSON merge), if the
    #: target declares one. ``None`` → fall back to ``mcp-setup.sh``.
    mcp_config: Path | None = None
    mcp_format: str | None = None
    #: Single-carrier (owner-ratified 2026-12-08): ``mcp.disabled: true``
    #: declares NO MCP registration for this target — the carrier lives in
    #: another target's harness config. ``register_mcp`` returns the
    #: disabled note (never the ``mcp-setup.sh`` fallback) and setup/update
    #: clean the stale vesma entry the target's legacy surface may still
    #: carry (:meth:`_remove_legacy_editor_mcp_entry`).
    mcp_disabled: bool = False

    def is_detected(self) -> bool:
        """A target is detected if ANY of its detect paths exists."""
        return any(p.exists() for p in self.detect_paths)

    def dest_for(self, kind: str, rel: Path) -> Path:
        """Map a pack-relative artefact path to its deploy destination.

        ``layout: nested`` targets rewrite a flat ``vesma-recall.md`` skill
        into ``vesma-recall/SKILL.md``. Pack sources that are ALREADY
        directory-shaped (``<name>/SKILL.md``) pass through unchanged, so
        both pack layouts work with both target layouts.
        """
        base = self.deploy_map[kind]
        if self.layout == "nested" and kind == "skills" and rel.name != "SKILL.md":
            return base / rel.parent / rel.stem / "SKILL.md"
        return base / rel


@dataclass(frozen=True)
class TargetsConfig:
    """Parsed ``targets.yaml`` — immutable collection of targets."""

    targets: tuple[Target, ...]

    def get(self, name: str) -> Target | None:
        return next((t for t in self.targets if t.name == name), None)

    def detected(self) -> tuple[Target, ...]:
        return tuple(t for t in self.targets if t.is_detected())


def _expand(path: str, home: Path | None = None) -> Path:
    """Expand ``~`` in a path, optionally against an alternate home.

    ``home`` lets ``vesma integration setup --home <dir>`` deploy into a
    foreign environment (another container's home, a dotfiles repo, …)
    without rewriting targets.yaml.
    """
    if path.startswith("~") and home is not None:
        rest = path[1:].lstrip("/")
        return home / rest if rest else home
    return Path(path).expanduser()


def validate_precedence(name: str, value: object) -> str:
    """Validate a ``precedence:`` value (ADR-0034 MS-0); return it as ``str``.

    Unknown modes raise ``ValueError`` (fail-closed — a typo must never
    silently deploy under the default mode). ``replace`` / ``off`` pass
    validation but are not enforced yet (see ``PRECEDENCE_MODES_KNOWN``).
    """
    if not isinstance(value, str) or value not in PRECEDENCE_MODES_KNOWN:
        known = ", ".join(sorted(PRECEDENCE_MODES_KNOWN))
        raise ValueError(
            f"targets.yaml: target '{name}'.precedence must be one of: {known} (got {value!r})"
        )
    if value not in PRECEDENCE_MODES_ENFORCED:
        # Recognized but honest: the mode is accepted so configs can be
        # written ahead of MS-1, with a loud log line.
        logger.warning(
            "target %r: precedence %r is recognized but not enforced yet "
            "(arrives with the memory-switch MS-1 wave, ADR-0034) — "
            "deploying under the default %r behavior",
            name,
            value,
            DEFAULT_PRECEDENCE,
        )
    return value


def load_targets(config_path: Path | None = None, home: Path | None = None) -> TargetsConfig:
    """Load and parse ``integrations/targets.yaml``.

    Args:
        config_path: Explicit path to a ``targets.yaml``. When ``None`` the
            file shipped inside the package tree is used. Resolution order:

            1. Source-tree layout (``src/vesma/.../integrations/targets.yaml``)
               — works for editable / repo checkouts.
            2. Installed-package layout via ``importlib.resources`` — works
               for wheels that ship ``vesma/integrations/targets.yaml``
               (added in v2.0.1 via ``[tool.hatch.build.targets.wheel.force-include]``).
            3. Upward search for an ``integrations/`` sibling of any parent.
            4. CWD fallback (used in tests).
        home: Alternate home directory for ``~`` expansion (see ``_expand``).

    Raises:
        FileNotFoundError: if the config file does not exist.
        ValueError: if the YAML is structurally invalid.
    """
    if config_path is None:
        config_path = _resolve_pack_targets()

    if not config_path.exists():
        raise FileNotFoundError(f"targets.yaml not found: {config_path}")

    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "targets" not in raw:
        raise ValueError(
            f"targets.yaml: expected top-level 'targets' key, got {type(raw).__name__}"
        )

    targets_raw = raw["targets"]
    if not isinstance(targets_raw, dict):
        raise ValueError(
            f"targets.yaml: 'targets' must be a mapping, got {type(targets_raw).__name__}"
        )

    targets: list[Target] = []
    for name, spec in targets_raw.items():
        if not isinstance(spec, dict):
            raise ValueError(f"targets.yaml: target '{name}' must be a mapping")

        detect_raw = spec.get("detect", [])
        if not isinstance(detect_raw, list):
            raise ValueError(f"targets.yaml: target '{name}'.detect must be a list")
        detect_paths = tuple(
            _expand(d["path"], home) for d in detect_raw if isinstance(d, dict) and "path" in d
        )

        deploy_raw = spec.get("deploy", {})
        if not isinstance(deploy_raw, dict):
            raise ValueError(f"targets.yaml: target '{name}'.deploy must be a mapping")
        deploy_map = {
            kind: _expand(path, home) for kind, path in deploy_raw.items() if isinstance(path, str)
        }
        agents_md_path = deploy_raw.get(ArtefactKind.AGENTS_MD.value)
        if isinstance(agents_md_path, str) and agents_md_path.rstrip().endswith("/"):
            raise ValueError(
                f"targets.yaml: target '{name}'.deploy.agents_md must be a FILE path "
                "(the stamped block inside it), not a directory"
            )

        mcp_raw = spec.get("mcp")
        if mcp_raw is not None and not isinstance(mcp_raw, dict):
            raise ValueError(f"targets.yaml: target '{name}'.mcp must be a mapping")
        mcp_disabled = False
        mcp_config: Path | None = None
        mcp_format: str | None = None
        if isinstance(mcp_raw, dict) and "disabled" in mcp_raw:
            disabled_raw = mcp_raw["disabled"]
            if not isinstance(disabled_raw, bool):
                raise ValueError(
                    f"targets.yaml: target '{name}'.mcp.disabled must be a boolean, "
                    f"got {type(disabled_raw).__name__}"
                )
            if disabled_raw and ("config" in mcp_raw or "format" in mcp_raw):
                # Fail closed: a disabled target declares NO MCP registration —
                # config/format alongside it is a registry authoring error.
                raise ValueError(
                    f"targets.yaml: target '{name}'.mcp: 'disabled: true' is mutually "
                    "exclusive with 'config'/'format' — a disabled target declares "
                    "NO MCP registration (single-carrier)"
                )
            mcp_disabled = disabled_raw
        elif isinstance(mcp_raw, dict) and isinstance(mcp_raw.get("config"), str):
            mcp_config = _expand(mcp_raw["config"], home)
            mcp_format = str(mcp_raw.get("format", "agents")) if mcp_raw.get("format") else None

        fmt = str(spec.get("format", "copy"))
        precedence = validate_precedence(name, spec.get("precedence", DEFAULT_PRECEDENCE))
        targets.append(
            Target(
                name=name,
                detect_paths=detect_paths,
                deploy_map=deploy_map,
                format=fmt,
                layout=str(spec.get("layout", "flat")),
                precedence=precedence,
                mcp_config=mcp_config,
                mcp_format=mcp_format,
                mcp_disabled=mcp_disabled,
            )
        )

    return TargetsConfig(targets=tuple(targets))


# ── Version stamping ──────────────────────────────────────────────────────────


def make_stamp(version: str) -> str:
    """Build the stamp comment for a given version (current generation)."""
    return f"<!-- vesma-integration: v{version} -->"


def stamp_content(content: str, version: str, *, line_comment: bool = False) -> str:
    """Inject or replace the version stamp in file content.

    The stamp is placed on the first line after any shebang (``#!``) or
    YAML front-matter block (``--- ... ---``). It MUST sit after the
    front-matter so it never breaks parsers that require the file to
    start with ``---`` (skill loaders, front-matter extractors).

    If a stamp already exists — wherever it is — it is removed first
    and re-inserted at the correct position. This self-heals files
    stamped by older releases that placed the stamp *before* the
    front-matter delimiter, which broke skill loading (``description
    is required``) by hiding the front-matter from parsers.

    ``line_comment=True`` prefixes the stamp with ``//`` so it stays a valid
    comment in TypeScript/JavaScript artefacts (the Pi MCP bridge) — the
    underlying stamp text is identical, only the comment syntax adapts.
    """
    stamp = make_stamp(version)
    prefix = "// " if line_comment else ""

    # Strip every existing stamp line first, wherever it sits. A stamp
    # before the opening ``---`` is the bug we are healing; a stamp after
    # front-matter is the correct case we are refreshing. Either way the
    # canonical position is recomputed below so the result is identical.
    lines = content.splitlines(keepends=True)
    cleaned = [line for line in lines if not STAMP_PATTERN.search(line)]

    # Find the insertion point: after a leading shebang and/or front-matter.
    insert_at = 0
    in_frontmatter = False
    for i, line in enumerate(cleaned):
        stripped = line.strip()
        if stripped.startswith("#!"):
            insert_at = i + 1
            continue
        if stripped == "---":
            if not in_frontmatter:
                # Opening front-matter delimiter — skip the whole block.
                in_frontmatter = True
                continue
            # Closing delimiter — insert after this line.
            in_frontmatter = False
            insert_at = i + 1
            continue
        if in_frontmatter:
            continue
        break

    cleaned.insert(insert_at, prefix + stamp + "\n")
    return "".join(cleaned)


def read_stamp(content: str) -> str | None:
    """Extract the version from a stamped file, or ``None`` if unstamped.

    Recognizes the current ``vesma-integration`` generation only — see
    :data:`STAMP_PATTERN`.
    """
    match = STAMP_PATTERN.search(content)
    return match.group(1) if match else None


# ── Schemas kind (byte-identical deployment + sidecar manifest) ───────────────


def schemas_manifest(version: str, checksums: dict[str, str]) -> str:
    """Render the stamped sidecar manifest for the ``schemas`` kind.

    The schema files themselves deploy byte-identical to the canon pin (a
    JSON Schema must stay valid JSON for schema validators — an inline
    HTML-comment stamp would break parsing), so the ordinary file stamp
    lives on this sidecar instead: its RAW text carries the regular
    ``vesma-integration`` marker, which keeps ownership detection and
    uninstall discipline uniform across kinds, while ``json.loads`` of the
    body still works for any consumer that reads the manifest itself.

    The trailing ``\\n`` plus the marker line after the closing brace keep
    the payload parseable via the standard trick of ignoring trailing
    non-JSON content (``JSONDecoder.raw_decode``).
    """
    ordered = dict(sorted(checksums.items()))
    payload = {
        "schema_version": 1,
        "kind": ArtefactKind.SCHEMAS.value,
        "source": dict(SCHEMAS_SOURCE_PIN),
        "deployed_version": version,
        "files": ordered,
    }
    body = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False)
    return f"{make_stamp(version)}\n{body}\n"


# ── AGENTS.md block engine ────────────────────────────────────────────────────


def _read_user_text(dest: Path) -> str:
    """Read a user-owned text file verbatim (no newline translation).

    ``open(..., newline="")`` keeps ``\r\n`` sequences intact so the
    never-clobber guarantee holds for CRLF files too. Raises
    ``UnicodeDecodeError`` for non-UTF-8 content — callers treat that as
    "not ours, skip" rather than crashing the run.
    """
    with dest.open("r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _atomic_write_text(dest: Path, text: str) -> None:
    """Write ``text`` verbatim (no newline translation), atomically.

    The payload lands in a same-directory temp file first and is moved
    into place with ``os.replace`` — a crash mid-write can never truncate
    the user's standing-instructions file.
    """
    tmp = dest.with_name(dest.name + ".vesma-tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()


def render_agents_md_block(content: str, version: str) -> str:
    """Wrap ``content`` in the stamped BEGIN/END block markers.

    Markers are emitted in the current ``vesma:integration`` generation —
    the only one 6.0 writes or recognizes. The result always ends with a
    newline so appending further user content (or a future block refresh)
    never glues onto the END marker.
    """
    body = content if content.endswith("\n") else content + "\n"
    return (
        f"<!-- vesma:integration:v{version} BEGIN -->\n"
        f"{body}"
        f"<!-- vesma:integration:v{version} END -->\n"
    )


def strip_agents_md_block(content: str) -> tuple[str, str | None]:
    """Remove every paired vesma block from ``content``.

    Returns ``(cleaned_content, version_of_first_removed_block)``. Only
    PAIRED blocks (BEGIN … END, any versions) are removed — an unpaired
    marker (e.g. half a block a user edited away) is left untouched, since
    removing text without its terminator could eat user content. Note the
    scope: EVERY paired vesma-marked block is removed, including one a
    user has quoted inside their own notes — the markers are treated as
    owned by vesma. Blocks stamped by previous brand generations are not
    matched (clean sheet) — they are foreign content, reported by deploy
    diagnostics, never silently rewritten.

    Everything outside the removed regions is preserved byte-for-byte.
    """
    match = AGENTS_MD_BLOCK_RE.search(content)
    if match is None:
        return content, None
    version = match.group("version")
    cleaned = AGENTS_MD_BLOCK_RE.sub("", content)
    return cleaned, version


def read_agents_md_version(content: str) -> str | None:
    """Extract the version from the first vesma block, or ``None``."""
    match = AGENTS_MD_BLOCK_RE.search(content)
    return match.group("version") if match else None


# ── Codex TOML merge engine (ADR-0024 P-B.3) ──────────────────────────────────
#
# The Codex CLI config (``~/.codex/config.toml``) is TOML, and the stdlib
# ``tomllib`` (3.11+) is deliberately read-only — there is no stdlib TOML
# writer and no third-party dependency is allowed. The engine therefore
# merges at the TEXT level: the managed ``[mcp_servers.<key>]`` region
# (its header line through the line before the next table header) is
# regenerated and spliced in place; every byte outside that region is
# preserved verbatim. Both the original and the merged text are validated
# with ``tomllib``, and the merge is additionally checked to change
# nothing outside ``mcp_servers`` — any drift refuses the write
# (fail-closed, never corrupt the user's config).


def _toml_escape(value: str) -> str:
    """Render a Python string as a TOML basic-string literal."""
    out = value.replace("\\", "\\\\").replace('"', '\\"')
    out = out.replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")
    return f'"{out}"'


def _toml_value(value: Any) -> str:
    """Render a scalar as a TOML value literal (str/bool/int/float only)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return _toml_escape(value)
    raise ValueError(f"unsupported TOML value type: {type(value).__name__}")


def _toml_header_name(raw: str) -> str:
    """Normalize a TOML header path (trim whitespace, strip outer quotes)."""
    name = raw.strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in ("'", '"'):
        name = name[1:-1].strip()
    return name


def _toml_table_spans(text: str) -> list[tuple[str, int, int]]:
    """All TOML table headers in *text* as ``(path, start, body_start)``.

    ``start`` is the offset of the header line's first character;
    ``body_start`` is the offset just after the header line's newline.
    Multi-line values whose continuation lines happen to look like headers
    can confuse this text-level scan — callers never trust it alone: every
    produced merge is re-parsed and shape-compared before any write.
    """
    spans: list[tuple[str, int, int]] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        match = TOML_TABLE_HEADER_RE.match(line)
        if match:
            spans.append((_toml_header_name(match.group("name")), offset, offset + len(line)))
        offset += len(line)
    return spans


def _toml_locate_table(text: str, table: str) -> tuple[int, int] | None:
    """Span of the ``[table]`` region: header start → next header / EOF.

    Child tables (``[table.sub]``) are NOT part of the span — each has its
    own header, so a span rewrite can never swallow their content.
    """
    spans = _toml_table_spans(text)
    for i, (name, start, _) in enumerate(spans):
        if name == table:
            end = spans[i + 1][1] if i + 1 < len(spans) else len(text)
            return start, end
    return None


def _codex_server_table(name: str, command: str, args: list[str], env: dict[str, Any]) -> str:
    """Render the managed ``[mcp_servers.<name>]`` table text.

    Shape mirrors the Codex preset (``integrations/mcp-presets.md``):
    ``command``, ``args``, optional ``env`` inline table. Raises
    ``ValueError`` for env values that have no minimal TOML rendering.
    """
    lines = [f"[{CODEX_MCP_ROOT}.{name}]"]
    lines.append(f"command = {_toml_escape(command)}")
    lines.append("args = [" + ", ".join(_toml_escape(a) for a in args) + "]")
    if env:
        body = ", ".join(f"{_toml_escape(k)} = {_toml_value(v)}" for k, v in env.items())
        lines.append(f"env = {{ {body} }}")
    return "\n".join(lines) + "\n"


# ── Result types ──────────────────────────────────────────────────────────────


@dataclass
class FileResult:
    """Outcome for a single file in a deploy/verify/update/uninstall run."""

    source: Path
    destination: Path
    status: DeployStatus
    deployed_version: str | None = None
    note: str = ""


@dataclass
class DeployResult:
    """Aggregate result of a deploy operation across one or more targets."""

    target_name: str
    files: list[FileResult] = field(default_factory=list)
    mcp_registered: bool = False
    mcp_note: str = ""
    #: A1 redirect-refresh (Phase 1, 6.23.4): one row per carrier-owned
    #: surface whose owning carrier is OLDER than this release (or of
    #: unreadable freshness). The deploy leg still never writes beside a
    #: carrier; the CLI layer turns these rows into the redirect report
    #: and a loud exit 3 — the refresh belongs to the owning channel and
    #: is never auto-executed in Phase 1.
    redirects: list[CarrierRedirect] = field(default_factory=list)

    @property
    def deployed_count(self) -> int:
        return sum(
            1 for f in self.files if f.status in (DeployStatus.DEPLOYED, DeployStatus.UPDATED)
        )

    @property
    def skipped_count(self) -> int:
        return sum(1 for f in self.files if f.status == DeployStatus.SKIPPED)


@dataclass
class VerifyResult:
    """Aggregate result of a verify operation."""

    target_name: str
    files: list[FileResult] = field(default_factory=list)

    @property
    def all_current(self) -> bool:
        return all(f.status == DeployStatus.CURRENT for f in self.files) and len(self.files) > 0

    @property
    def stale_count(self) -> int:
        return sum(1 for f in self.files if f.status == DeployStatus.STALE)

    @property
    def missing_count(self) -> int:
        return sum(1 for f in self.files if f.status == DeployStatus.MISSING)


@dataclass
class UninstallResult:
    """Aggregate result of an uninstall operation."""

    target_name: str
    removed: list[Path] = field(default_factory=list)
    skipped_user_files: list[Path] = field(default_factory=list)
    #: SEC-major #2 (ArchCom 2026-10-01): whether the MCP server entry the
    #: pack registered was removed (and the operator-facing note).
    mcp_unregistered: bool = False
    mcp_note: str = ""


@dataclass(frozen=True)
class SkillPruneResult:
    """Aggregate result of a duplicate-skills prune.

    ``moved`` pairs every relocated entry with its backup destination (the
    report surface — "print what was moved and where"); ``backup_dir`` is
    ``None`` when there was nothing to prune (no directory is created for
    an empty prune — a re-run never leaves fresh empty backup shells).
    """

    #: The scanned flat-skills surface (the ``agents`` target's skills dir).
    skills_dir: Path
    #: Where the duplicates were (or would be, under ``dry_run``) moved.
    backup_dir: Path | None
    #: ``(source, backup_destination)`` per relocated entry.
    moved: tuple[tuple[Path, Path], ...] = ()
    #: Entries left untouched: foreign names and unstamped ``vesma-*`` dirs.
    kept: int = 0


@dataclass(frozen=True)
class HomePruneResult:
    """Aggregate of one prune run over the flat-skills table of one home.

    All surfaces of a run share ONE timestamped backup root (recover
    the whole batch by moving it back); ``backup_dir`` is ``None`` when
    the run moved nothing — idempotency contract: a clean machine never
    leaves fresh empty backup shells behind.
    """

    home: Path
    #: Per-surface results, in table order (only surfaces that exist).
    surfaces: tuple[SkillPruneResult, ...] = ()
    backup_dir: Path | None = None

    @property
    def moved_total(self) -> int:
        return sum(len(item.moved) for item in self.surfaces)


# ── Manager ───────────────────────────────────────────────────────────────────


class IntegrationManager:
    """Orchestrates detection, deploy, verify, update, uninstall.

    The manager is stateless aside from the resolved pack root and version.
    All operations are idempotent.
    """

    def __init__(
        self,
        version: str,
        pack_root: Path | None = None,
        targets_config: TargetsConfig | None = None,
        home: Path | None = None,
    ) -> None:
        self.version = version
        self.pack_root = pack_root or self._default_pack_root()
        self.home = Path(home) if home is not None else Path.home()
        self.targets = targets_config or load_targets(home=home)

    @staticmethod
    def _default_pack_root() -> Path:
        """Resolve the shipped ``integrations/`` directory.

        Works both in editable installs (``src/vesma/...``) and wheel
        installs where the package lives under ``site-packages``. Resolution
        order mirrors :func:`_resolve_pack_targets`:

        1. Source-tree layout (``src/vesma/.../integrations``).
        2. Installed-package layout via ``importlib.resources``.
        3. Upward search for an ``integrations/`` sibling.
        4. CWD fallback (used in tests).
        """
        here = Path(__file__).resolve()
        # 1. Editable / repo layout: src/vesma/cli/integration.py → up 4 levels
        candidate = here.parent.parent.parent.parent / "integrations"
        if candidate.is_dir():
            return candidate
        # 2. Installed-package layout via importlib.resources.
        try:
            from importlib.resources import files

            pack_integrations = files("vesma") / "integrations"
            if pack_integrations.is_dir():
                return Path(str(pack_integrations))
        except (ImportError, ModuleNotFoundError, FileNotFoundError):
            pass
        # 3. Fallback: search upward for an integrations/ sibling.
        for parent in here.parents:
            maybe = parent / "integrations"
            if maybe.is_dir():
                return maybe
        # 4. Last resort: assume CWD (used in tests).
        return Path.cwd() / "integrations"

    # ── Pack discovery ────────────────────────────────────────────────────────

    def _pack_files(self, kind: ArtefactKind) -> list[Path]:
        """Return sorted deployable files for a given artefact kind."""
        directory = self.pack_root / kind.value
        if not directory.is_dir():
            return []
        files: list[Path] = []
        for path in sorted(directory.rglob("*")):
            if not path.is_file():
                continue
            if path.name == ".gitkeep":
                continue
            if (
                kind is ArtefactKind.SCHEMAS
                and path.parent == directory
                and path.name == "README.md"
            ):
                # The provenance README documents the vendored pack — it is
                # pack documentation, not a deployable schema artefact.
                continue
            if path.suffix not in DEPLOYABLE_SUFFIXES:
                continue
            files.append(path)
        return files

    def _all_pack_files(self) -> dict[ArtefactKind, list[Path]]:
        return {kind: self._pack_files(kind) for kind in ArtefactKind}

    def _target_expected_dests(
        self,
        target: Target,
        all_files: dict[ArtefactKind, list[Path]] | None = None,
    ) -> set[Path]:
        """Every destination path ANY artefact kind of this target may own.

        Issue #448 (P3): several kinds may map into the SAME deploy
        directory (hermes deploys both ``instructions`` and ``skills``
        into ``~/.hermes/skills/``). Extra-file scans and orphan removal
        must judge a file against the destinations of the whole TARGET,
        not of a single kind — otherwise each kind misclassifies the
        other kind's freshly deployed files as stale orphans (verify
        false ``stale``/``missing`` warnings; ``update`` even deleted
        them). The schemas kind also owns its sidecar manifest.
        """
        files_by_kind = all_files if all_files is not None else self._all_pack_files()
        expected: set[Path] = set()
        for kind, files in files_by_kind.items():
            dest_dir = target.deploy_map.get(kind.value)
            if dest_dir is None:
                continue
            if kind is ArtefactKind.AGENTS_MD:
                # The deploy-map value is the shared FILE the block lives in.
                expected.add(dest_dir)
            elif kind is ArtefactKind.SCHEMAS:
                expected.update(dest_dir / src.name for src in files)
                expected.add(dest_dir / SCHEMAS_MANIFEST_NAME)
            else:
                for src in files:
                    rel = src.relative_to(self.pack_root / kind.value)
                    expected.add(target.dest_for(kind.value, rel))
        return expected

    def _agents_md_content(self) -> tuple[str, Path | None]:
        """Concatenate the ``agents_md`` pack fragments into one block body.

        Returns ``(content, first_source_path)``. Multiple fragments (sorted
        by path) are joined with a blank line, so the pack can grow extra
        always-on fragments without schema changes. With an empty pack
        returns ``("", None)`` — deploy/verify then skip the kind.
        """
        files = self._pack_files(ArtefactKind.AGENTS_MD)
        if not files:
            return "", None
        content = "\n\n".join(p.read_text(encoding="utf-8").strip() for p in files) + "\n"
        return content, files[0]

    # ── Schemas kind: byte-identical files + sidecar manifest ────────────────

    def _schema_checksums(self, files: list[Path]) -> dict[str, str]:
        """Compute sha256 of each schema file keyed by its file name."""
        checksums: dict[str, str] = {}
        for src in files:
            digest = hashlib.sha256(src.read_bytes()).hexdigest()
            checksums[src.name] = digest
        return checksums

    def _deploy_schemas(
        self, dest_dir: Path, files: list[Path], *, dry_run: bool
    ) -> list[FileResult]:
        """Deploy the schema pack byte-identical plus the stamped manifest.

        Unlike every other file-copy kind, schema files are written
        WITHOUT the inline version stamp: JSON Schema files must stay
        valid JSON for schema validators. Ownership is recorded in
        ``vesma-schemas.manifest.json`` (stamped, JSON body) written into
        the same directory. Idempotency contract per file: CURRENT when
        the deployed bytes are identical AND the manifest carries the
        current version; UPDATED when bytes match but the manifest is
        stale (version bump re-deploy); DEPLOYED for new files.

        Cascade review SEC P3-4: BEFORE any write, the pack file
        checksums are verified against ``SCHEMAS_SOURCE_PIN["sha256"]``
        — a tampered pack (drifted digest, unpinned pack file, or stale
        pin entry) raises ``ValueError`` and NOTHING deploys. The pin
        protocol (ADR-0003) must never mint a clean-pin manifest over
        wrong bytes.
        """
        results: list[FileResult] = []

        checksums = self._schema_checksums(files)
        # SCHEMAS_SOURCE_PIN is a heterogeneous literal; its "sha256"
        # member is the name -> digest table (kept as a cast — the pin
        # table shape is pinned by test_source_pin_table_matches_shipped_bytes).
        pin_sha = cast(dict[str, str], SCHEMAS_SOURCE_PIN["sha256"])
        drifted = sorted(n for n, d in checksums.items() if pin_sha.get(n) != d)
        unpinned = sorted(set(checksums) - set(pin_sha))
        stale_pin = sorted(set(pin_sha) - set(checksums))
        if drifted or unpinned or stale_pin:
            raise ValueError(
                "schemas pack does not match SCHEMAS_SOURCE_PIN "
                f"({SCHEMAS_SOURCE_PIN['repo']}@{SCHEMAS_SOURCE_PIN['tag']}) — "
                f"drifted={drifted} unpinned={unpinned} stale_pin={stale_pin}; "
                "refusing to deploy (re-vendor the pack from the pin tag)"
            )

        manifest_path = dest_dir / SCHEMAS_MANIFEST_NAME
        existing_manifest_version: str | None = None
        if manifest_path.exists():
            existing_manifest_version = read_stamp(
                manifest_path.read_text(encoding="utf-8", errors="replace")
            )

        manifest = schemas_manifest(self.version, checksums)

        for src in files:
            dest = dest_dir / src.name
            if dest.exists():
                existing = dest.read_bytes()
                if existing == src.read_bytes() and existing_manifest_version == self.version:
                    results.append(
                        FileResult(
                            source=src,
                            destination=dest,
                            status=DeployStatus.CURRENT,
                            deployed_version=self.version,
                            note="byte-identical and manifest up to date",
                        )
                    )
                    continue
                if not dry_run:
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(src.read_bytes())
                results.append(
                    FileResult(
                        source=src,
                        destination=dest,
                        status=DeployStatus.UPDATED,
                        deployed_version=self.version,
                        note=(
                            f"manifest refreshed from v{existing_manifest_version}"
                            if existing_manifest_version
                            else "content refreshed"
                        ),
                    )
                )
                continue

            if not dry_run:
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(src.read_bytes())
            results.append(
                FileResult(
                    source=src,
                    destination=dest,
                    status=DeployStatus.DEPLOYED,
                    deployed_version=self.version,
                    note="byte-identical schema deployed",
                )
            )

        # Refresh the manifest whenever its version is stale or absent.
        needs_manifest_write = existing_manifest_version != self.version
        if needs_manifest_write and not dry_run:
            dest_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(manifest_path, manifest)

        results.append(
            FileResult(
                source=Path("<schemas-manifest>"),
                destination=manifest_path,
                status=(
                    DeployStatus.CURRENT
                    if existing_manifest_version == self.version
                    else (
                        DeployStatus.UPDATED
                        if existing_manifest_version is not None
                        else DeployStatus.DEPLOYED
                    )
                ),
                deployed_version=self.version,
                note="stamped sidecar manifest",
            )
        )
        return results

    # ── Deploy ─────────────────────────────────────────────────────────────────

    def deploy(
        self,
        target_name: str,
        *,
        dry_run: bool = False,
    ) -> DeployResult:
        """Deploy all pack files to a single target.

        Files are stamped with the current version and copied into the
        target's deploy directories. Existing stamped files are updated;
        user files are never touched.
        """
        target = self.targets.get(target_name)
        if target is None:
            raise ValueError(f"Unknown target: {target_name!r}")

        result = DeployResult(target_name=target_name)

        for kind, files in self._all_pack_files().items():
            if kind is ArtefactKind.AGENTS_MD:
                # Block injection — handled after the file-copy loop (the
                # deploy-map value is a FILE, not a directory).
                continue
            dest_dir = target.deploy_map.get(kind.value)
            if dest_dir is None:
                # Target doesn't accept this artefact kind — skip silently.
                # Not every target supports every kind (e.g. generic-copilot
                # only has prompts, copilot has instructions+skills). Logging a
                # noisy "no deploy map" row for every unsupported kind makes
                # the output look like something is broken when it isn't.
                logger.debug(
                    "target %r has no deploy map for %s — skipping silently",
                    target_name,
                    kind.value,
                )
                continue

            if kind is ArtefactKind.SCHEMAS:
                # Byte-identical copy path with the sidecar manifest —
                # handled by the dedicated schemas engine (no inline stamp).
                result.files.extend(self._deploy_schemas(dest_dir, files, dry_run=dry_run))
                continue

            if kind is ArtefactKind.SKILLS and self._carrier_owns_skills(target):
                # Carrier-skills wave (2026-12-14): a live zcode plugin
                # carrier IS the skills surface for the zcode-family
                # targets — the flat deploy leg is skipped (honest SKIPPED
                # rows, every other kind deploys as before) and the stamped
                # flat copies already in the destination are removed (the
                # duplicate layer the owner demolished). Unstamped foreign
                # files are never touched.
                #
                # A1 redirect-refresh (Phase 1, 6.23.4): the skip is now
                # the three-valued validator's SKIP_FRESH or
                # REDIRECT_OWNER verdict — «не писать дубль ≠ не
                # обновлять». The verdict runs over the OWNING faces
                # (review F2): the zcode surface is owned by the
                # zcode-cache face, the agents COMPAT layer by every hub
                # face — one stale/unknown owning face redirects, and the
                # report gets a row PER redirecting face. Nothing is ever
                # auto-executed here.
                owning_faces = (
                    ALL_CARRIER_FACES
                    if target.name in AGENTS_COMPAT_SKILLS_TARGETS
                    else frozenset({"zcode-cache"})
                )
                _, redirect_sightings = self._carrier_state_for_faces(owning_faces)
                result.files.extend(
                    self._skip_carrier_skills(target, files, dest_dir, dry_run=dry_run)
                )
                for sighting in redirect_sightings:
                    result.redirects.append(self._carrier_redirect(target.name, "skills", sighting))
                continue

            if kind is ArtefactKind.AGENTS and self._carrier_owns_agents(target):
                # Carrier-first agents (HIM wave 2026-12-24, card b192f6c9,
                # doctrine «частное над общим»): a live plugin carrier that
                # BUNDLES the agents payload IS the agents surface for the
                # targets that name it (:data:`AGENTS_CARRIER_TARGETS`) —
                # the same skip+stamped-only-sweep class as the carrier-
                # skills leg, plus redirect rows keyed ``kind="agents"``
                # when an owning face needs a refresh through its owning
                # channel. Without the bundle proof the leg below deploys
                # the flat fallback exactly as before (pin).
                _, redirect_sightings = self._carrier_state_for_faces(AGENTS_CARRIER_FACES)
                result.files.extend(
                    self._skip_carrier_agents(target, files, dest_dir, dry_run=dry_run)
                )
                for sighting in redirect_sightings:
                    result.redirects.append(self._carrier_redirect(target.name, "agents", sighting))
                continue

            for src in files:
                rel = src.relative_to(self.pack_root / kind.value)
                dest = target.dest_for(kind.value, rel)
                transform = (
                    rewrite_plugin_tool_names
                    if kind is ArtefactKind.AGENTS and self._carrier_serves_mcp(target)
                    else None
                )
                file_result = self._deploy_file(src, dest, dry_run=dry_run, transform=transform)
                result.files.append(file_result)

        agents_md_dest = target.deploy_map.get(ArtefactKind.AGENTS_MD.value)
        if agents_md_dest is not None:
            result.files.append(self._deploy_agents_md(agents_md_dest, dry_run=dry_run))

        return result

    def _carrier_serves_mcp(self, target: Target) -> bool:
        """True when a live zcode plugin carrier serves this target's MCP.

        The per-channel naming gate (2026-12-15): the same presence signal
        as the MCP-registration skip (:data:`ZCODE_CARRIER_TARGETS` + a
        detected carrier) — plugin-served MCP exposes the tools under the
        ``mcp__plugin_vesma_vesma__`` namespace, so the agents' ``tools:``
        lists deploy in the prefixed form. Carrier-less targets keep the
        bare ``mcp__vesma__vesma_`` spelling (manual harness-config
        registration). Machine-level since Phase 1 (6.23.4): the carrier
        may sit in any known home of this machine (cross-home probe).
        """
        return target.name in ZCODE_CARRIER_TARGETS and any(
            s.face == "zcode-cache" for s in discover_carriers(self.home)
        )

    def _carrier_state_for_faces(
        self, faces: frozenset[str]
    ) -> tuple[CarrierVerdict, list[CarrierSighting]]:
        """Three-valued verdict over the OWNING carrier faces (review F2).

        Mixed-face fleet honesty: the verdict runs per OWNING face — a
        fresh sibling face must never hide a stale owning face behind a
        machine-wide freshest (that was a false-clean skip with NO
        redirect row). REDIRECT wins over SKIP: any stale/unknown owning
        face redirects, and the returned sightings name EVERY such face
        (one redirect row each, bounded by the detector count). Empty
        face set or no owning sighting →
        :attr:`CarrierVerdict.DEPLOY_SELF`. The verdict mechanics are
        reused (:func:`carrier_surface_verdict`) — this is face-scoping
        at the call site, not a redesign.
        """
        owning = [s for s in discover_carriers(self.home) if s.face in faces]
        if not owning:
            return CarrierVerdict.DEPLOY_SELF, []
        states = [carrier_surface_verdict(s.carrier, self.version) for s in owning]
        if any(state is CarrierVerdict.REDIRECT_OWNER for state in states):
            return CarrierVerdict.REDIRECT_OWNER, [
                s
                for s, state in zip(owning, states, strict=True)
                if state is CarrierVerdict.REDIRECT_OWNER
            ]
        return CarrierVerdict.SKIP_FRESH, []

    def _carrier_owns_skills(self, target: Target) -> bool:
        """True when a live vesma plugin carrier owns this target's skills surface.

        Carrier-skills canon (canon wave-3; one-organism wave 2026-12-11):
        on the zcode-family targets (:data:`ZCODE_CARRIER_TARGETS`) a live
        zcode plugin carrier carries the SAME skills the CLI once deployed
        flat — the CLI never mints flat copies beside it, the same vestige
        rule as the MCP registration skip. Keyed by TARGET NAME (the
        ``agents`` compat layer shares its format with carrier-less
        harnesses, which keep their own story when no carrier is installed).

        Dual-surface retire (6.23.3 train): the ``agents`` compat layer
        (:data:`AGENTS_COMPAT_SKILLS_TARGETS`) additionally counts the VS
        Code agent-plugins carrier (:meth:`_plugin_carrier_present` — the
        same presence gate as the copilot MCP-registration skip), because
        harnesses with the hub plugin installed compat-read
        ``~/.agents/skills`` beside their plugin faces — the flat copies
        are the visible duplicate layer in the harness skill panel. MCP
        registration and per-channel tool naming stay keyed on the zcode
        carrier only (:meth:`_carrier_serves_mcp` is untouched).
        """
        if self._carrier_serves_mcp(target):
            return True
        return target.name in AGENTS_COMPAT_SKILLS_TARGETS and self._plugin_carrier_present()

    def _agents_carrier_live(self) -> bool:
        """Whether a live carrier on this machine BUNDLES the agents surface.

        The payload-conditional twin of the skills presence gate: an
        OWNING-face sighting (:data:`AGENTS_CARRIER_FACES`) whose plugin
        payload really ships ``agents/*.md`` (:func:`
        carrier_bundles_agents`). Presence alone is NOT enough — the hub
        payload fix lands on the hub's own release train, so until that
        version is in the market every installed carrier keeps the flat
        CLI layer as the only agent surface. Machine-scoped like the
        other carrier gates (cross-home :func:`discover_carriers`).
        """
        return any(
            s.face in AGENTS_CARRIER_FACES and carrier_bundles_agents(s.carrier)
            for s in discover_carriers(self.home)
        )

    def _carrier_owns_agents(self, target: Target) -> bool:
        """True when an agents-bundling plugin carrier owns this surface.

        Keyed by TARGET NAME (:data:`AGENTS_CARRIER_TARGETS`) exactly like
        the skills rule — a target without an ``agents`` deploy line can
        never be owned (the deploy loop skips the kind before this gate
        anyway). Unlike skills, ownership requires the BUNDLE PROOF:
        a live carrier that predates the agents payload does not serve
        agents, and the flat fallback stays bit-for-bit unchanged (pin:
        the 6.23.x carrier + flat agents machine must keep deploying).
        """
        if target.name not in AGENTS_CARRIER_TARGETS:
            return False
        return self._agents_carrier_live()

    def _skip_carrier_flat_surface(
        self,
        target: Target,
        files: list[Path],
        dest_dir: Path,
        kind: ArtefactKind,
        *,
        skip_note: str,
        removal_note: str,
        dry_run: bool,
    ) -> list[FileResult]:
        """Shared engine of the carrier-owned flat-surface skip.

        One SKIPPED ``FileResult`` per pack file with ``skip_note`` (honest
        record: nothing written), followed by the stamped-only sweep: flat
        copies already in the destination carrying a valid
        ``vesma-integration`` stamp are removed with ``removal_note`` —
        the resurrection class. Files without the stamp are never ours and
        stay untouched — the same discipline as :meth:`_remove_orphans`.

        TOCTOU note (accepted residual, review 2026-12-18): a carrier
        installed between the probe and the write re-opens a flat
        duplicate for one run — the next run's probe sees it and the
        sweep removes it (stamped-only); no lock is taken by design.
        """
        results: list[FileResult] = []
        for src in files:
            rel = src.relative_to(self.pack_root / kind.value)
            results.append(
                FileResult(
                    source=src,
                    destination=target.dest_for(kind.value, rel),
                    status=DeployStatus.SKIPPED,
                    note=skip_note,
                )
            )

        if dest_dir.is_dir():
            for path in sorted(dest_dir.rglob("*")):
                if not path.is_file() or path.name == ".gitkeep":
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
                deployed_version = read_stamp(content)
                if deployed_version is None:
                    # User file — not ours, leave it alone.
                    continue
                # Stamped flat copy beside the carrier — duplicate layer,
                # remove it (the carrier serves the same surface).
                if not dry_run:
                    path.unlink()
                    self._cleanup_empty_parents(path, dest_dir)
                results.append(
                    FileResult(
                        source=Path(f"<carrier-{kind.value}>"),
                        destination=path,
                        status=DeployStatus.UPDATED,
                        deployed_version=deployed_version,
                        note=removal_note,
                    )
                )
        return results

    def _skip_carrier_skills(
        self, target: Target, files: list[Path], dest_dir: Path, *, dry_run: bool
    ) -> list[FileResult]:
        """Skip the flat-skills deploy leg under a live carrier, then sweep.

        The skills instantiation of :meth:`_skip_carrier_flat_surface` —
        notes verbatim from the carrier-skills wave (2026-12-14), pinned
        by the existing tests: SKIPPED rows carry
        :data:`ZCODE_CARRIER_SKILLS_NOTE`, removals the «stamped flat copy
        removed — skills owned by the vesma plugin carrier» line. The
        resurrection class this rides (the 6.21.0 self-update re-deploy
        minted the flat layer back beside the live carrier on 2026-12-14)
        applies unchanged.
        """
        return self._skip_carrier_flat_surface(
            target,
            files,
            dest_dir,
            ArtefactKind.SKILLS,
            skip_note=ZCODE_CARRIER_SKILLS_NOTE,
            removal_note="stamped flat copy removed — skills owned by the vesma plugin carrier",
            dry_run=dry_run,
        )

    def _skip_carrier_agents(
        self, target: Target, files: list[Path], dest_dir: Path, *, dry_run: bool
    ) -> list[FileResult]:
        """Skip the flat-agents deploy leg under an agents-bundling carrier.

        The agents instantiation of :meth:`_skip_carrier_flat_surface`
        (HIM wave 2026-12-24, card b192f6c9): SKIPPED rows carry
        :data:`ZCODE_CARRIER_AGENTS_NOTE`, removals name the agents
        surface. The same stamped-only sweep class — user and foreign
        agent files (the GCW layer, unstamped edits) are never touched.
        """
        return self._skip_carrier_flat_surface(
            target,
            files,
            dest_dir,
            ArtefactKind.AGENTS,
            skip_note=ZCODE_CARRIER_AGENTS_NOTE,
            removal_note="stamped flat copy removed — agents owned by the vesma plugin carrier",
            dry_run=dry_run,
        )

    # ── Duplicate-skills prune ─────────────────────────────────────────────────

    @staticmethod
    def _entry_is_stamped_vesma(entry: Path) -> bool:
        """Whether a skills-dir entry provably belongs to the CLI layer.

        A file carries the current-generation stamp itself; a directory is
        ours when ANY file inside it does (the nested ``<name>/SKILL.md``
        layout). Content is read with ``errors="replace"`` — an undecodable
        payload simply never matches the stamp, never crashes the scan.

        Symlink guard (security-class for the Phase 2 healer; review fix
        round 2026-12-18): the scan never descends THROUGH a symlink —
        neither a symlinked SUBDIRECTORY (``vesma-x/link -> elsewhere``
        pointing at stamped content outside the entry) nor an ENTRY that
        is itself a symlink to a directory with a stamped payload
        (without the entry-level guard the ``is_dir()`` branch below
        would read through the link into foreign content; the entry is
        never provably ours then). Whether ``rglob`` follows directory
        symlinks is interpreter-dependent (empirically it does NOT on
        3.12/3.13-era CPython; the 3.13+ ``recurse_symlinks`` API makes
        it a knob), so the child filter below stays ALWAYS-ON as
        insurance: a no-op on interpreters that never follow, a hard
        stop on any interpreter whose ``**`` starts following. The
        entry's own top-level symlinked FILES still count — the
        ``is_file()`` branch reads through a file symlink by design
        (its payload is the link target's content — a stamp there IS a
        stamp inside the entry).
        """
        if entry.is_symlink() and not entry.is_file():
            return False  # entry-level dir-symlink: never provably ours
        if entry.is_file():
            content = entry.read_text(encoding="utf-8", errors="replace")
            return read_stamp(content) is not None
        if entry.is_dir():
            for path in entry.rglob("*"):
                if path.is_symlink() and not path.is_file():
                    continue  # symlinked DIRECTORY: never descend
                if not path.is_file():
                    continue
                if read_stamp(path.read_text(encoding="utf-8", errors="replace")) is not None:
                    return True
        return False

    def _prune_backup_dir(self) -> Path:
        """Timestamped backup root for a prune run (MOVE, never delete).

        Follows the installer's backup-dir conventions: a dated directory
        under the vesma state home of the SERVED home (``<home>/.local/
        share/vesma/backups/skills-prune-<UTC>`` — the same own-home
        discipline as the self-update catalog), so a run is recoverable by
        moving the directory back. Within one run the source names are
        unique, so destinations cannot collide; across runs the timestamp
        isolates the batches.
        """
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        return self.home / ".local" / "share" / "vesma" / "backups" / f"skills-prune-{stamp}"

    def _prune_surface(
        self,
        dest_dir: Path,
        *,
        dry_run: bool,
        backup_dir: Path,
        planned: set[Path],
    ) -> SkillPruneResult:
        """Move stamped ``vesma-*`` duplicates out of ONE flat surface.

        Selection discipline (unchanged from the 6.23.3 mover — security-
        class, pinned): only entries named ``vesma-*``
        (:data:`VESMA_SKILL_PREFIX`) carrying a valid ``vesma-integration``
        stamp (:meth:`_entry_is_stamped_vesma`, symlink-guard intact) move;
        foreign names and unstamped ``vesma-*`` directories are user
        property and stay untouched. The backup directory is created only
        when a real move happens (idempotency: a clean surface never
        leaves an empty shell). ``planned`` names already claimed in this
        run — surfaces collide on identical entry names, and within ONE
        run every source must land on a distinct destination (suffix
        counter, deterministic across dry-run and apply).
        """
        kept = 0
        candidates: list[Path] = []
        if dest_dir.is_dir():
            for entry in sorted(dest_dir.iterdir()):
                if entry.name.startswith(VESMA_SKILL_PREFIX) and self._entry_is_stamped_vesma(
                    entry
                ):
                    candidates.append(entry)
                else:
                    kept += 1

        if not candidates:
            return SkillPruneResult(skills_dir=dest_dir, backup_dir=None, kept=kept)

        if not dry_run:
            backup_dir.mkdir(parents=True, exist_ok=True)
        moved: list[tuple[Path, Path]] = []
        for entry in candidates:
            dest = backup_dir / entry.name
            suffix = 2
            while dest in planned or dest.exists():
                dest = backup_dir / f"{entry.name}-{suffix}"
                suffix += 1
            planned.add(dest)
            if not dry_run:
                shutil.move(str(entry), str(dest))
            moved.append((entry, dest))
        return SkillPruneResult(
            skills_dir=dest_dir, backup_dir=backup_dir, moved=tuple(moved), kept=kept
        )

    def prune_duplicate_skills(self, *, dry_run: bool = False) -> SkillPruneResult:
        """Move stamped ``vesma-*`` duplicates out of ``~/.agents/skills/``.

        The single-surface entry point of the dual-surface repair (6.23.3
        train), preserved verbatim for ``setup --prune-duplicates`` and
        its pins; the whole-table mover is :meth:`prune_flat_skill_surfaces`.

        Raises:
            ValueError: if the shipped registry has no ``agents`` skills
                surface (never expected — pinned by the registry tests).
        """
        target = self.targets.get("agents")
        if target is None:
            raise ValueError("Unknown target: 'agents'")
        dest_dir = target.deploy_map.get(ArtefactKind.SKILLS.value)
        if dest_dir is None:
            raise ValueError("Target 'agents' has no skills deploy surface")
        return self._prune_surface(
            dest_dir, dry_run=dry_run, backup_dir=self._prune_backup_dir(), planned=set()
        )

    def prune_flat_skill_surfaces(self, *, dry_run: bool = False) -> HomePruneResult:
        """Whole-table prune of one home: the §3.D mover over the flat table.

        Surfaces come from :func:`flat_skill_surfaces` (registry-derived,
        never hardcoded strings): every deployed skills surface plus the
        retired legacy paths. One timestamped backup root per run, move
        only (never delete), stamped-only selection, idempotent — the
        invariants of :meth:`prune_duplicate_skills` applied across the
        table. Surfaces that do not exist on this home are silently out
        of scope (nothing to move, no rows).

        Agents-class extension (HIM wave 2026-12-24, card b192f6c9): the
        registry-derived flat-AGENTS table (:func:`flat_agent_surfaces`)
        rides the SAME mover, but CARRIER-GATED — its surfaces are swept
        only while a live owning-face carrier bundles the agents payload
        (:meth:`_agents_carrier_live`); without the private layer the
        flat agent files are the legitimate fallback surface and never
        prune victims. The skills-class table semantics are untouched.
        """
        backup_dir = self._prune_backup_dir()
        planned: set[Path] = set()
        results: list[SkillPruneResult] = []
        surfaces = list(flat_skill_surfaces(self.home, self.targets))
        if self._agents_carrier_live():
            surfaces.extend(flat_agent_surfaces(self.home, self.targets))
        for _label, surface in surfaces:
            if not surface.is_dir():
                continue
            results.append(
                self._prune_surface(
                    surface, dry_run=dry_run, backup_dir=backup_dir, planned=planned
                )
            )
        moved = sum(len(item.moved) for item in results)
        # the path is REPORTED for a planned move (dry-run shows where the
        # batch would land) but the directory itself is only ever created
        # by a real mover pass — a run that moved nothing keeps None.
        return HomePruneResult(
            home=self.home, surfaces=tuple(results), backup_dir=backup_dir if moved else None
        )

    def _assemble_agents_md_file(self, existing: str, block_body: str) -> tuple[str, str | None]:
        """Build the desired full content of an AGENTS.md file.

        Returns ``(desired_content, existing_block_version)`` where
        ``existing_block_version`` is the version of the block currently in
        the content (``None`` if absent). The user's content is preserved
        byte-for-byte, INCLUDING line-ending style. An existing block is
        replaced IN PLACE — spliced at its exact offset, so instruction
        ordering relative to user content never changes. Only on first
        injection is a missing trailing newline on the user's last line
        repaired (one ``\\n``) so the injected block never glues onto
        user text.
        """
        new_block = render_agents_md_block(block_body, self.version)
        match = AGENTS_MD_BLOCK_RE.search(existing)
        if match is None:
            base = existing
            if base and not base.endswith("\n"):
                base += "\n"
            return base + new_block, None
        # Splice at the old block's exact span — ordering is preserved.
        desired = existing[: match.start()] + new_block + existing[match.end() :]
        return desired, match.group("version")

    def _deploy_agents_md(self, dest: Path, *, dry_run: bool) -> FileResult:
        """Inject or refresh the stamped block inside a shared AGENTS.md file.

        Idempotent: re-running with the same pack content and version reports
        CURRENT and writes nothing. An existing block (older version or
        drifted content) is replaced IN PLACE — user content around it is
        never touched. A file still carrying a previous-brand-generation
        block (``mnemos:integration``) is refused: 6.0 does not recognize
        legacy markers as its own, and silently appending a second block
        would leave contradictory standing instructions — remove the legacy
        block (5.x uninstall or manual edit), then re-run the deploy.
        """
        block_body, src = self._agents_md_content()
        if src is None:
            return FileResult(
                source=Path("<agents-md-pack>"),
                destination=dest,
                status=DeployStatus.SKIPPED,
                note="no agents_md pack content shipped",
            )

        try:
            existing = _read_user_text(dest) if dest.exists() else ""
        except UnicodeDecodeError:
            return FileResult(
                source=src,
                destination=dest,
                status=DeployStatus.SKIPPED,
                note="destination is not valid UTF-8 — refusing to touch a file we cannot parse",
            )
        if "mnemos:integration:v" in existing:
            return FileResult(
                source=src,
                destination=dest,
                status=DeployStatus.SKIPPED,
                note=(
                    "legacy mnemos:integration block present — no longer supported "
                    "(6.0 reads vesma:integration only); remove the legacy block "
                    "(5.x uninstall or manual edit), then re-run this deploy"
                ),
            )
        desired, existing_version = self._assemble_agents_md_file(existing, block_body)

        if existing_version is not None and existing == desired:
            return FileResult(
                source=src,
                destination=dest,
                status=DeployStatus.CURRENT,
                deployed_version=self.version,
                note="block already up to date",
            )

        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(dest, desired)
        return FileResult(
            source=src,
            destination=dest,
            status=DeployStatus.UPDATED if existing_version is not None else DeployStatus.DEPLOYED,
            deployed_version=self.version,
            note=(
                f"block updated from v{existing_version}"
                if existing_version is not None
                else "block injected into AGENTS.md"
            ),
        )

    def _deploy_file(
        self,
        src: Path,
        dest: Path,
        *,
        dry_run: bool,
        transform: Callable[[str], str] | None = None,
    ) -> FileResult:
        """Deploy a single file, returning the outcome.

        ``transform`` applies a deploy-channel rewrite to the pack content
        BEFORE stamping (the agents' per-channel MCP tool naming, 2026-12-
        15) — the comparison against an existing destination runs over the
        TRANSFORMED bytes, so a channel switch redeploys honestly.

        Issue #448 (multi-target one-pass contract): a destination file we
        cannot parse (non-UTF-8) is reported SKIPPED and left untouched —
        the same refuse-to-touch discipline as the ``agents_md`` kind —
        instead of raising. An unguarded read here used to abort the whole
        CLI target loop, so every target AFTER the failing one silently
        never deployed.
        """
        content = src.read_text(encoding="utf-8")
        if transform is not None:
            content = transform(content)
        stamped = stamp_content(
            content, self.version, line_comment=src.suffix in LINE_COMMENT_SUFFIXES
        )

        if dest.exists():
            try:
                existing = dest.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                return FileResult(
                    source=src,
                    destination=dest,
                    status=DeployStatus.SKIPPED,
                    note=(
                        "destination is not valid UTF-8 — refusing to touch a file we cannot parse"
                    ),
                )
            existing_version = read_stamp(existing)
            if existing_version == self.version and existing == stamped:
                return FileResult(
                    source=src,
                    destination=dest,
                    status=DeployStatus.CURRENT,
                    deployed_version=self.version,
                    note="already up to date",
                )
            # Update in place (stale or content changed).
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(stamped, encoding="utf-8")
            return FileResult(
                source=src,
                destination=dest,
                status=DeployStatus.UPDATED,
                deployed_version=self.version,
                note=(
                    f"updated from v{existing_version}" if existing_version else "content refreshed"
                ),
            )

        # New deployment.
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(stamped, encoding="utf-8")
        return FileResult(
            source=src,
            destination=dest,
            status=DeployStatus.DEPLOYED,
            deployed_version=self.version,
        )

    # ── Verify ────────────────────────────────────────────────────────────────

    def verify(self, target_name: str) -> VerifyResult:
        """Compare deployed files against the shipped pack.

        For each pack file, checks if the deployed copy exists and is current.
        Also scans deploy directories for extra files (user-created or stale
        vesma files no longer in the pack) and reports them as SKIPPED.
        """
        target = self.targets.get(target_name)
        if target is None:
            raise ValueError(f"Unknown target: {target_name!r}")

        result = VerifyResult(target_name=target_name)
        all_files = self._all_pack_files()
        # Target-wide destination set (issue #448 P3): with several kinds
        # sharing one deploy directory, a file owned by another kind of the
        # SAME target must never be reported as an extra/stale orphan here.
        expected_dests = self._target_expected_dests(target, all_files)

        for kind, files in all_files.items():
            if kind is ArtefactKind.AGENTS_MD:
                # Block presence/version/content — checked after the loop.
                continue
            dest_dir = target.deploy_map.get(kind.value)
            if dest_dir is None:
                continue

            if kind is ArtefactKind.SKILLS and self._carrier_owns_skills(target):
                # Carrier-skills wave (2026-12-14): with a live zcode plugin
                # carrier the skills surface of the zcode-family targets is
                # the carrier's, not the CLI's — verify has nothing to
                # attest, so the kind is skipped entirely (the same
                # not-applicable treatment as a kind missing from the
                # deploy map). Reporting the pack skills as MISSING
                # would nag forever: the deploy skip (:meth:`_skip_carrier_skills`)
                # guarantees they never exist. Reconciliation surfacing for
                # leftover flat copies lives in doctor (report-only).
                continue

            if kind is ArtefactKind.AGENTS and self._carrier_owns_agents(target):
                # The same attestation rule for the agents surface (HIM wave
                # 2026-12-24): under an agents-bundling carrier the flat
                # copies are not the CLI's surface — no MISSING rows; without
                # the bundle proof verify attests the flat layer as before.
                continue

            if kind is ArtefactKind.SCHEMAS:
                # Byte-identical content + manifest version/stamp checks.
                result.files.extend(self._verify_schemas(dest_dir, files))
                continue

            for src in files:
                rel = src.relative_to(self.pack_root / kind.value)
                dest = target.dest_for(kind.value, rel)
                result.files.append(self._verify_file(src, dest))

            # Scan for extra files in the deploy dir (user files or stale vesma files).
            if dest_dir.exists():
                for path in sorted(dest_dir.rglob("*")):
                    if not path.is_file() or path in expected_dests:
                        continue
                    if path.name == ".gitkeep":
                        continue
                    content = path.read_text(encoding="utf-8", errors="replace")
                    deployed_version = read_stamp(content)
                    if deployed_version is not None:
                        # Stamped but not in pack — stale vesma file (removed from pack).
                        result.files.append(
                            FileResult(
                                source=NOT_IN_PACK_SOURCE,
                                destination=path,
                                status=DeployStatus.STALE,
                                deployed_version=deployed_version,
                                note="stamped file no longer in pack — safe to uninstall",
                            )
                        )
                    else:
                        result.files.append(
                            FileResult(
                                source=Path("<user-file>"),
                                destination=path,
                                status=DeployStatus.SKIPPED,
                                note="user file — not managed by Vesma",
                            )
                        )

        agents_md_dest = target.deploy_map.get(ArtefactKind.AGENTS_MD.value)
        if agents_md_dest is not None:
            result.files.append(self._verify_agents_md(agents_md_dest))

        return result

    def _verify_agents_md(self, dest: Path) -> FileResult:
        """Verify the stamped block in a shared AGENTS.md file."""
        _, src = self._agents_md_content()
        source = src if src is not None else Path("<agents-md-pack>")

        if not dest.exists():
            return FileResult(
                source=source,
                destination=dest,
                status=DeployStatus.MISSING,
                note="no AGENTS.md file — block not deployed",
            )

        try:
            existing = _read_user_text(dest)
        except UnicodeDecodeError:
            return FileResult(
                source=source,
                destination=dest,
                status=DeployStatus.SKIPPED,
                note="destination is not valid UTF-8 — cannot verify",
            )
        deployed_version = read_agents_md_version(existing)
        if deployed_version is None:
            return FileResult(
                source=source,
                destination=dest,
                status=DeployStatus.MISSING,
                note="no vesma block in file — not injected yet",
            )
        if deployed_version != self.version:
            return FileResult(
                source=source,
                destination=dest,
                status=DeployStatus.STALE,
                deployed_version=deployed_version,
                note=f"block v{deployed_version} != current v{self.version}",
            )

        block_body, _ = self._agents_md_content()
        desired, _ = self._assemble_agents_md_file(existing, block_body)
        if existing != desired:
            return FileResult(
                source=source,
                destination=dest,
                status=DeployStatus.STALE,
                deployed_version=deployed_version,
                note="block content drifted from pack — update restores it",
            )
        return FileResult(
            source=source,
            destination=dest,
            status=DeployStatus.CURRENT,
            deployed_version=self.version,
        )

    def _verify_file(self, src: Path, dest: Path) -> FileResult:
        if not dest.exists():
            return FileResult(
                source=src,
                destination=dest,
                status=DeployStatus.MISSING,
                note="not deployed",
            )

        try:
            existing = dest.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            # Same contract as _deploy_file (issue #448): an unreadable file
            # at a pack destination is reported, never fatal.
            return FileResult(
                source=src,
                destination=dest,
                status=DeployStatus.SKIPPED,
                note="destination is not valid UTF-8 — cannot verify",
            )
        deployed_version = read_stamp(existing)
        if deployed_version is None:
            return FileResult(
                source=src,
                destination=dest,
                status=DeployStatus.SKIPPED,
                note="no vesma stamp — user file, not ours",
            )
        if deployed_version != self.version:
            return FileResult(
                source=src,
                destination=dest,
                status=DeployStatus.STALE,
                deployed_version=deployed_version,
                note=f"deployed v{deployed_version} != current v{self.version}",
            )
        return FileResult(
            source=src,
            destination=dest,
            status=DeployStatus.CURRENT,
            deployed_version=self.version,
        )

    def _verify_schemas(self, dest_dir: Path, files: list[Path]) -> list[FileResult]:
        """Verify deployed schemas: byte-identity + manifest stamp/version.

        The manifest doubles as the ownership marker for the directory: it
        must carry the regular stamp. Schema files are verified by content
        (sha256 of the deployed bytes vs the pack), never by an inline
        stamp. Extra ``*.json`` files in the directory are classified the
        usual way — stamped-but-unmanaged (schema files have no inline
        stamp, so a schema file can only be stamped if it is a manifest
        copy from another deploy, which is stale) vs unstamped user files.
        """
        results: list[FileResult] = []

        manifest_path = dest_dir / SCHEMAS_MANIFEST_NAME
        manifest_version: str | None = None
        manifest_exists = False
        if manifest_path.exists():
            manifest_version = read_stamp(
                manifest_path.read_text(encoding="utf-8", errors="replace")
            )
            manifest_exists = True
        if not manifest_exists:
            results.append(
                FileResult(
                    source=Path("<schemas-manifest>"),
                    destination=manifest_path,
                    status=DeployStatus.MISSING,
                    note="no sidecar manifest — schemas not deployed",
                )
            )

        # The manifest is always a reported row: it is the ownership marker
        # for the whole kind (see _deploy_schemas / _uninstall_schemas).
        if manifest_exists:
            if manifest_version is None:
                results.append(
                    FileResult(
                        source=Path("<schemas-manifest>"),
                        destination=manifest_path,
                        status=DeployStatus.SKIPPED,
                        note="manifest carries no vesma stamp — not ours",
                    )
                )
            elif manifest_version != self.version:
                results.append(
                    FileResult(
                        source=Path("<schemas-manifest>"),
                        destination=manifest_path,
                        status=DeployStatus.STALE,
                        deployed_version=manifest_version,
                        note=f"manifest v{manifest_version} != current v{self.version}",
                    )
                )
            else:
                results.append(
                    FileResult(
                        source=Path("<schemas-manifest>"),
                        destination=manifest_path,
                        status=DeployStatus.CURRENT,
                        deployed_version=self.version,
                    )
                )

        seen_dests: set[Path] = {manifest_path}
        for src in files:
            dest = dest_dir / src.name
            seen_dests.add(dest)
            if not dest.exists():
                results.append(
                    FileResult(
                        source=src,
                        destination=dest,
                        status=DeployStatus.MISSING,
                        note="not deployed",
                    )
                )
                continue
            if dest.read_bytes() != src.read_bytes():
                results.append(
                    FileResult(
                        source=src,
                        destination=dest,
                        status=DeployStatus.STALE,
                        deployed_version=manifest_version,
                        note="deployed bytes differ from pack — update restores them",
                    )
                )
                continue
            if manifest_version is None:
                results.append(
                    FileResult(
                        source=src,
                        destination=dest,
                        status=DeployStatus.SKIPPED,
                        note="bytes match pack but no stamped manifest — not ours",
                    )
                )
                continue
            if manifest_version != self.version:
                results.append(
                    FileResult(
                        source=src,
                        destination=dest,
                        status=DeployStatus.STALE,
                        deployed_version=manifest_version,
                        note=f"manifest v{manifest_version} != current v{self.version}",
                    )
                )
                continue
            results.append(
                FileResult(
                    source=src,
                    destination=dest,
                    status=DeployStatus.CURRENT,
                    deployed_version=self.version,
                )
            )

        # Extra files in the deploy dir: classify as ours-stale vs user.
        if dest_dir.exists():
            for path in sorted(dest_dir.rglob("*")):
                if not path.is_file() or path in seen_dests:
                    continue
                if path.name == ".gitkeep":
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
                deployed_version = read_stamp(content)
                if deployed_version is not None:
                    results.append(
                        FileResult(
                            source=Path("<not-in-pack>"),
                            destination=path,
                            status=DeployStatus.STALE,
                            deployed_version=deployed_version,
                            note="stamped file no longer in pack — safe to uninstall",
                        )
                    )
                else:
                    results.append(
                        FileResult(
                            source=Path("<user-file>"),
                            destination=path,
                            status=DeployStatus.SKIPPED,
                            note="user file — not managed by Vesma",
                        )
                    )
        return results

    # ── Update ────────────────────────────────────────────────────────────────

    def update(self, target_name: str, *, dry_run: bool = False) -> DeployResult:
        """Bring stale deployed files to the current version and remove orphans.

        Equivalent to ``deploy`` but, after deploying pack files, ALSO scans
        each target's deploy directories for stamped files that are no longer
        in the pack (orphans from a previous release) and removes them. This
        makes ``update`` symmetric with ``verify``: whatever ``verify`` flags
        as STALE, ``update`` clears — whether the staleness is an outdated
        stamp on an in-pack file (handled by ``deploy``) or a stamped file
        removed from the pack (handled here).

        User files (no vesma stamp) are never touched.

        Single-carrier (owner-ratified 2026-12-08): a target that declares
        ``mcp.disabled: true`` additionally gets the legacy-editor cleanup
        leg (:meth:`_cleanup_disabled_legacy_mcp`) — the stale vesma entry
        is removed from the deprecated editor ``mcp.json``.

        Carrier-skills (2026-12-14): on the zcode-family targets a live
        zcode plugin carrier rides the same skip+cleanup through
        ``deploy`` (:meth:`_skip_carrier_skills`) — flat skills are not
        re-minted and the stamped flat copies are swept. The agents twin
        (HIM wave 2026-12-24, card b192f6c9): under a live carrier that
        BUNDLES the agents payload, the flat agents leg rides the same
        skip+sweep (:meth:`_skip_carrier_agents`); without the bundle
        proof the flat fallback deploys unchanged.
        """
        # deploy() already updates stale in-pack files in place.
        result = self.deploy(target_name, dry_run=dry_run)
        # Now remove orphaned stamped files not in the current pack.
        self._remove_orphans(target_name, result, dry_run=dry_run)
        # Single-carrier self-heal for disabled targets (idempotent).
        self._cleanup_disabled_legacy_mcp(target_name, result, dry_run=dry_run)
        return result

    def _remove_orphans(
        self,
        target_name: str,
        result: DeployResult,
        *,
        dry_run: bool,
    ) -> None:
        """Remove stamped files in deploy dirs that are not in the current pack.

        Reuses the orphan-detection logic from :meth:`verify` (scan deploy dir
        for stamped files not in pack) and the safe-removal logic from
        :meth:`uninstall` (unlink + clean empty parents). Appends one
        ``FileResult`` per removed orphan to ``result.files`` so callers see
        what was cleaned up.
        """
        target = self.targets.get(target_name)
        if target is None:
            raise ValueError(f"Unknown target: {target_name!r}")

        # Target-wide destination set (issue #448 P3): with several kinds
        # sharing one deploy directory (hermes: instructions + skills both
        # → ~/.hermes/skills/), orphan removal must NEVER remove a file
        # that another kind of the same target just deployed. The old
        # per-kind expected-set wiped the whole shared directory on every
        # update (deploy re-wrote it, then each kind deleted the other
        # kind's files as "orphans").
        all_files = self._all_pack_files()
        expected_dests = self._target_expected_dests(target, all_files)

        scanned_dirs: set[Path] = set()
        for kind in all_files:
            if kind is ArtefactKind.AGENTS_MD:
                # The block lives inside a shared user file — orphan removal
                # does not apply (update refreshes it in place instead).
                continue
            dest_dir = target.deploy_map.get(kind.value)
            if dest_dir is None or not dest_dir.exists() or dest_dir in scanned_dirs:
                continue
            scanned_dirs.add(dest_dir)

            for path in sorted(dest_dir.rglob("*")):
                if not path.is_file() or path in expected_dests:
                    continue
                if path.name == ".gitkeep":
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
                deployed_version = read_stamp(content)
                if deployed_version is None:
                    # User file — not ours, leave it alone.
                    continue
                # Stamped but not in pack — orphan. Remove it.
                if not dry_run:
                    path.unlink()
                    self._cleanup_empty_parents(path, dest_dir)
                result.files.append(
                    FileResult(
                        source=Path("<not-in-pack>"),
                        destination=path,
                        status=DeployStatus.UPDATED,
                        deployed_version=deployed_version,
                        note="orphaned stamped file removed (no longer in pack)",
                    )
                )

    # ── Uninstall ──────────────────────────────────────────────────────────────

    def uninstall(self, target_name: str, *, dry_run: bool = False) -> UninstallResult:
        """Remove ONLY files carrying the pack's version stamp.

        Recognizes the current ``vesma-integration`` generation only (clean
        sheet) — files stamped by previous brand generations are no longer
        provably ours and survive uninstall untouched. User-created files
        (no stamp) are
        never deleted. The method scans each deploy directory recursively
        for stamped files and also unregisters the MCP server entry the
        pack registered (SEC-major #2, ArchCom 2026-10-01) — foreign MCP
        entries are never touched.

        The plugin carrier (a bootstrap-plugin install under
        ``~/.vscode/agent-plugins/``, owner-ratified 2026-12-08) is NOT
        touched by uninstall — it belongs to the plugin manager, not to
        this pack. Only the user-config MCP entry is cleaned here; a host
        that keeps running through the carrier stays wired after uninstall.
        """
        target = self.targets.get(target_name)
        if target is None:
            raise ValueError(f"Unknown target: {target_name!r}")

        result = UninstallResult(target_name=target_name)

        for kind in ArtefactKind:
            if kind is ArtefactKind.AGENTS_MD:
                # Shared user file — strip only the stamped block below.
                continue
            dest_dir = target.deploy_map.get(kind.value)
            if dest_dir is None or not dest_dir.exists():
                continue

            if kind is ArtefactKind.SCHEMAS:
                self._uninstall_schemas(dest_dir, result, dry_run=dry_run)
                continue

            for path in sorted(dest_dir.rglob("*")):
                if not path.is_file():
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
                if read_stamp(content) is not None:
                    if not dry_run:
                        path.unlink()
                        # Clean up empty parent dirs (but not the deploy root).
                        self._cleanup_empty_parents(path, dest_dir)
                    result.removed.append(path)
                else:
                    result.skipped_user_files.append(path)

        agents_md_dest = target.deploy_map.get(ArtefactKind.AGENTS_MD.value)
        if agents_md_dest is not None:
            removed = self._uninstall_agents_md(agents_md_dest, dry_run=dry_run)
            if removed is not None:
                result.removed.append(removed)

        # SEC-major #2: take down the MCP registration this pack added.
        # Dry-run reports what would happen without touching the config.
        if not dry_run:
            ok, note = self.unregister_mcp(target_name)
            result.mcp_unregistered = ok
            result.mcp_note = note
        else:
            result.mcp_note = "MCP entry removal skipped in dry-run"

        return result

    def _uninstall_schemas(self, dest_dir: Path, result: UninstallResult, *, dry_run: bool) -> None:
        """Uninstall deployed schemas — provably ours, never user files.

        Ownership evidence hierarchy (cascade review SEC P3-3):

        1. The stamped sidecar manifest is always ours → removed.
        2. A ``*.schema.json`` is ours ONLY by an inline stamp or by
           BYTE-IDENTITY with a CURRENT pack schema (same name, same
           sha256 — schema files deploy byte-identical, so a genuine
           deployment always matches). Manifest checksums are NOT
           ownership proof for the files they sit next to: the manifest
           is a plain on-disk file, and a co-writer of the deploy
           directory can forge one naming any foreign file — under the
           old rule that made uninstall delete files we never wrote.
           File-NAME overlap is equally insufficient (a foreign file
           named like a pack schema is still foreign).

        Consequence (the safe direction): a deployed copy that drifted
        from the current pack bytes — edited locally, left over from an
        older pack version, or foreign — is NOT provably ours and
        SURVIVES uninstall as a user file; ``update`` restores drifted
        genuine deployments in place before any uninstall would matter.

        Empty parent dirs are cleaned up to the deploy root afterwards.
        """
        manifest_path = dest_dir / SCHEMAS_MANIFEST_NAME

        # The manifest itself is stamped → ordinary ownership rule applies.
        if manifest_path.exists():
            if not dry_run:
                manifest_path.unlink()
            result.removed.append(manifest_path)

        # name → sha256 of the CURRENT pack schemas — the only
        # byte-identity registry ownership may rest on.
        pack_checksums = self._schema_checksums(self._pack_files(ArtefactKind.SCHEMAS))
        for path in sorted(dest_dir.rglob("*.schema.json")):
            if not path.is_file():
                continue
            content = path.read_text(encoding="utf-8", errors="replace")
            # An inline stamp is proof of ownership in every other kind —
            # keep that invariant here (verify flags such orphans as
            # "safe to uninstall"; uninstall must agree). Beyond that,
            # ONLY byte-identity with the current pack proves ownership;
            # anything else (drifted, older-version, foreign, or named in
            # a forged manifest) is a user file.
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            ours = read_stamp(content) is not None or pack_checksums.get(path.name) == digest
            if ours:
                if not dry_run:
                    path.unlink()
                result.removed.append(path)
            else:
                result.skipped_user_files.append(path)

        if not dry_run:
            self._cleanup_empty_parents(manifest_path, dest_dir)

    def _uninstall_agents_md(self, dest: Path, *, dry_run: bool) -> Path | None:
        """Remove the vesma block(s) from a shared AGENTS.md file.

        Removes every PAIRED vesma-marked block (any version — markers are
        treated as owned by vesma, including one a user has quoted); see
        :func:`strip_agents_md_block`. Previous-brand-generation blocks are
        foreign content (clean sheet) — they survive uninstall untouched.
        Returns the destination path when a
        block was found (the removal target), or ``None`` when there is
        nothing of ours in the file. If
        nothing but whitespace remains after the strip, the file itself is
        removed — deploy created it, and whitespace-only content is not user
        content. A file that still carries user content is kept.
        """
        if not dest.exists():
            return None
        try:
            existing = _read_user_text(dest)
        except UnicodeDecodeError:
            return None
        cleaned, version = strip_agents_md_block(existing)
        if version is None:
            return None
        if not dry_run:
            if cleaned.strip() == "":
                dest.unlink()
            else:
                _atomic_write_text(dest, cleaned)
        return dest

    @staticmethod
    def _cleanup_empty_parents(path: Path, root: Path) -> None:
        """Remove empty directories left after file deletion, up to root."""
        parent = path.parent
        while parent != root and parent.exists():
            try:
                next(parent.iterdir())
                return  # not empty — stop
            except StopIteration:
                parent.rmdir()
                parent = parent.parent

    # ── MCP registration ──────────────────────────────────────────────────────

    @staticmethod
    def _find_mcp_setup_script() -> Path | None:
        """Find ``mcp-setup.sh`` in source-tree, wheel, or upward search.

        Resolution order:

        1. **Source-tree layout** — ``src/vesma/cli/`` → up 4 levels →
           ``scripts/mcp-setup.sh`` (editable / repo installs).
        2. **Wheel layout** — ``importlib.resources.files("vesma") /
           "scripts" / "mcp-setup.sh"`` (pip-installed wheel).
        3. **Upward search** — walk parents of this file looking for a
           ``scripts/`` sibling (fallback for unusual layouts).

        Returns the first existing path, or ``None`` if not found anywhere.
        """
        here = Path(__file__).resolve()
        # 1. Source-tree layout: src/vesma/cli/integration.py → up 4 levels
        candidate = here.parent.parent.parent.parent / "scripts" / "mcp-setup.sh"
        if candidate.is_file():
            return candidate
        # 2. Wheel layout via importlib.resources.
        try:
            from importlib.resources import files

            script = files("vesma") / "scripts" / "mcp-setup.sh"
            if script.is_file():
                return Path(str(script))
        except (ImportError, ModuleNotFoundError, FileNotFoundError):
            pass
        # 3. Upward search for a scripts/ sibling.
        for parent in here.parents:
            candidate = parent / "scripts" / "mcp-setup.sh"
            if candidate.is_file():
                return candidate
        return None

    def register_mcp(
        self, target_name: str | None = None, vesma_bin: str | None = None
    ) -> tuple[bool, str]:
        """Register the MCP server for a target (or the legacy VS Code path).

        Targets that declare ``mcp.config`` in targets.yaml (zcode, agents,
        cursor, claude-code, windsurf, copilot) are registered by an
        in-place JSON merge that preserves every other key in the file; the
        ``codex`` target goes through the dedicated TOML-merge engine.
        Targets without one fall back to ``mcp-setup.sh`` (the legacy editor
        ``mcp.json`` writer), keeping the historical behaviour.

        Single-carrier (owner-ratified 2026-12-08): a target that declares
        ``mcp.disabled: true`` (``generic-copilot``) registers NOTHING — the
        call returns ``ok=True`` with the disabled note and never reaches
        the ``mcp-setup.sh`` fallback (the editor surface is upstream-
        deprecated and is cleaned, not written, by this pack).

        Plugin-carrier shift (owner-ratified bootstrap-plugin design,
        2026-12-08): when a vesma plugin carrier is installed under
        ``~/.vscode/agent-plugins/``, the copilot target's harness config
        write is SKIPPED — the plugin IS the MCP carrier, the CLI never
        writes a duplicate user-config entry next to it (carrier = plugin
        when present, else user config; installation order is irrelevant —
        setup re-run after installing the carrier just stops writing).

        zcode-family carrier shift (one-organism wave, 2026-12-11): the
        same rule extends to the ``zcode`` and ``agents`` targets — when a
        vesma plugin carrier is installed in the zcode harness cache
        (:func:`find_zcode_plugin_carrier`), those harness configs are the
        vestige class of the zcode dedup (incident 9e3d363f, canon
        wave-3): the CLI never mints a record beside the carrier, so a
        setup/doctor-fix re-run can no longer resurrect the demolished
        stdio entry. Carriers own registration per TARGET NAME (the
        ``agents`` mcp_format is shared with cursor/claude-code/windsurf,
        which have no zcode carrier).

        Second-home guard (2026-12 split-brain incident, card 86cf6972):
        the integration flow serves ONLY its own home — when the target
        home differs from this process's ``$HOME``, the whole MCP leg is
        skipped with an explicit note (never a failure, never silent):
        a stdio MCP entry pointing at a foreign local data_dir must never
        be written into another home's harness config.

        Additive-only (same incident): an EXISTING ``vesma`` MCP entry in
        the target config is never rewritten or downgraded — the entry
        form (stdio/local/TOML table) is written only when the config has
        no vesma entry yet; a drifted entry gets one visible warning line
        instead (:meth:`_register_mcp_json`, :meth:`_register_mcp_toml`).
        """
        target = self.targets.get(target_name) if target_name else None
        second_home_note = self._second_home_skip_note()
        if second_home_note is not None:
            # Second-home guard: skip the whole MCP leg — visible, not fatal.
            logger.warning("%s", second_home_note)
            return True, second_home_note
        if target is not None and target.mcp_disabled:
            # Single-carrier: the harness config managed by another target is
            # the only carrier — never a failure, never the editor fallback.
            return True, "MCP registration disabled by registry (single-carrier)"
        if (
            target is not None
            and target.mcp_config is not None
            and target.mcp_config == _expand(str(COPILOT_HARNESS_MCP_CONFIG), self.home)
            and self._plugin_carrier_present()
        ):
            # Plugin-carrier single-carrier shift: the installed bootstrap
            # plugin is the MCP carrier for the Copilot harness — the user
            # config entry would be a duplicate. Before the JSON merge write.
            return True, PLUGIN_CARRIER_MCP_NOTE
        if (
            target is not None
            and target.name in ZCODE_CARRIER_TARGETS
            and self._carrier_serves_mcp(target)
        ):
            # zcode-family carrier shift: the installed hub plugin owns MCP
            # registration for the zcode and agents targets — minting a
            # harness-config record beside it resurrects the vestige the
            # zcode dedup demolished (incident 9e3d363f).
            return True, ZCODE_CARRIER_MCP_NOTE
        if target is not None and target.mcp_format == "pi":
            return self._register_mcp_pi(target)
        if target is not None and target.mcp_format == "codex":
            return self._register_mcp_toml(target, vesma_bin=vesma_bin)
        if target is not None and target.mcp_config is not None:
            return self._register_mcp_json(target, vesma_bin=vesma_bin)
        return self._register_mcp_script(vesma_bin=vesma_bin)

    def _second_home_skip_note(self) -> str | None:
        """One-line skip reason when MCP registration targets a foreign home.

        Second-home guard (2026-12 split-brain incident, card 86cf6972):
        harness memory surfaces must ride the HTTP injector against the
        single canonical store, so a stdio MCP entry pointing at a local
        data_dir must never be minted inside another home's config from
        this process. ``None`` when the target home IS the process home.
        """
        process_home = Path(os.environ.get("HOME") or Path.home()).resolve()
        target_home = self.home.resolve()
        if target_home == process_home:
            return None
        return (
            f"MCP registration skipped: target home {target_home} is not this "
            f"process's $HOME ({process_home}) — run 'vesma integration setup' "
            "inside the owning home"
        )

    def _carrier_redirect(
        self, target_name: str, kind: str, sighting: CarrierSighting
    ) -> CarrierRedirect:
        """Build the A1 redirect row for a carrier-owned surface."""
        return CarrierRedirect(
            target=target_name,
            kind=kind,
            face=sighting.face,
            carrier_version=sighting.carrier.version,
            carrier_home=sighting.carrier.root,
            command=owning_channel_command(sighting),
        )

    def _plugin_carrier_present(self) -> bool:
        """Whether a live vesma plugin carrier serves this machine.

        Machine-level since Phase 1 (6.23.4): the cross-home probe runs
        every carrier detector across every known home
        (:func:`discover_carriers`) — a carrier in a distrobox sibling or
        a configured extra home counts exactly like a local one (the
        ratified machine-level carrier gates, 6.23.3 dual-surface retire,
        widened cross-home). A present carrier owns MCP registration for
        the Copilot harness — the CLI must not write a duplicate
        user-config entry (bootstrap-plugin design, owner-ratified
        2026-12-08).
        """
        return bool(discover_carriers(self.home))

    # ── MCP: Pi extension bridge ──────────────────────────────────────────────

    def _register_mcp_pi(self, target: Target) -> tuple[bool, str]:
        """ "Register" MCP for Pi by confirming the bridge extension is deployed.

        Pi has no MCP config file to merge into: TypeScript extensions ARE
        the tool surface. Registration therefore reduces to verifying that
        the stamped bridge (``integrations/extensions/vesma-mcp.ts``) sits
        in the target's extensions directory — which ``deploy()`` (always
        run before this in ``setup()``) has just placed there.
        """
        ext = target.mcp_config
        if ext is None:  # targets.yaml schema guarantees a path — fail closed
            return False, "target has no mcp_config path (targets.yaml schema drift)"
        if not ext.exists():
            return False, f"bridge extension missing: {ext} — run deploy first"
        deployed_version = read_stamp(ext.read_text(encoding="utf-8", errors="replace"))
        if deployed_version is None:
            return False, f"{ext} carries no vesma stamp — not our file"
        if deployed_version != self.version:
            return False, f"{ext} is stale (v{deployed_version} != v{self.version})"
        return True, f"MCP bridge deployed: {ext} (restart Pi or /reload to connect)"

    # ── MCP: Codex TOML-merge registration ────────────────────────────────────

    def _register_mcp_toml(self, target: Target, *, vesma_bin: str | None) -> tuple[bool, str]:
        """Merge the ``vesma`` server table into the Codex TOML config.

        Additive-only (2026-12 split-brain incident, card 86cf6972): the
        managed ``[mcp_servers.vesma]`` table is appended ONLY when the
        config has no vesma table yet. An existing table — including the
        inline-table / dotted-key form — is NEVER rewritten: it is
        compared with the fresh setup form and a drift gets one visible
        warning line instead. See the module-level ``Codex TOML merge
        engine`` section: the create splice is text-level, every byte
        outside the appended table is preserved, both texts are validated
        with ``tomllib``. Only the brand-primary ``[mcp_servers.vesma]``
        entry is managed; a foreign ``mnemos`` entry is preserved as data.
        """
        cfg_path = target.mcp_config
        if cfg_path is None:  # register_mcp dispatch guarantees a path — fail closed
            return False, "target has no mcp_config path (register_mcp dispatch drift)"
        try:
            text = _read_user_text(cfg_path) if cfg_path.exists() else ""
        except (OSError, UnicodeDecodeError) as exc:
            return False, f"cannot read {cfg_path}: {exc}"
        try:
            data = tomllib.loads(text) if text.strip() else {}
        except tomllib.TOMLDecodeError as exc:
            return False, f"cannot parse {cfg_path}: {exc}"
        servers = data.get(CODEX_MCP_ROOT)
        if servers is not None and not isinstance(servers, dict):
            return False, f"{cfg_path}: [{CODEX_MCP_ROOT}] is not a table"
        servers = servers if isinstance(servers, dict) else {}

        existing = servers.get(MCP_SERVER_KEY)
        ours = existing if isinstance(existing, dict) else None

        if ours is not None:
            # Additive-only guard: never touch an existing vesma table —
            # plain [table], inline table or dotted keys all stay as-is.
            # Compare with the form setup would mint today; warn on drift.
            expected = {
                "command": self._resolve_server_bin(vesma_bin),
                "args": ["mcp-server"],
                "env": self._mcp_env_defaults(),
            }
            if ours == expected:
                return True, f"MCP server already registered in {cfg_path}"
            note = (
                f"WARNING: existing [{CODEX_MCP_ROOT}.{MCP_SERVER_KEY}] table in {cfg_path} "
                "differs from the setup form — left untouched (additive-only); "
                "reconcile manually if the drift is unintended"
            )
            logger.warning("%s", note)
            return True, note

        bin_path = self._resolve_server_bin(vesma_bin)
        try:
            new_table = _codex_server_table(
                MCP_SERVER_KEY, bin_path, ["mcp-server"], self._mcp_env_defaults()
            )
        except ValueError as exc:
            return False, f"{cfg_path}: cannot render server table: {exc}"

        base = text
        if base and not base.endswith("\n"):
            base += "\n"
        if base.strip():
            base += "\n"  # blank separator before the appended table
        merged = base + new_table

        ok, problem = self._validate_toml_merge(data, servers, merged)
        if not ok:
            return False, f"{cfg_path}: {problem}"
        try:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(cfg_path, merged)
        except OSError as exc:
            return False, f"cannot write {cfg_path}: {exc}"
        return True, f"MCP server registered in {cfg_path}"

    def _validate_toml_merge(
        self,
        original_data: dict[str, Any],
        original_servers: dict[str, Any],
        merged: str,
    ) -> tuple[bool, str]:
        """Fail-closed validation of a TOML merge — before any write.

        The merged text must (a) parse, (b) keep every top-level table
        outside ``mcp_servers`` equal (as parsed data) to the original and
        (c) keep every foreign server entry inside ``mcp_servers`` equal.
        A memory-preserving splice always satisfies all three; a violation
        means the text scan misfired, so the merge is refused.
        """
        try:
            check = tomllib.loads(merged) if merged.strip() else {}
        except tomllib.TOMLDecodeError as exc:
            return False, f"merged TOML failed validation ({exc}) — file left untouched"
        before = {k: v for k, v in original_data.items() if k != CODEX_MCP_ROOT}
        after = {k: v for k, v in check.items() if k != CODEX_MCP_ROOT}
        if before != after:
            return False, "merged TOML drifts outside [mcp_servers] — file left untouched"
        merged_servers = check.get(CODEX_MCP_ROOT)
        managed = (MCP_SERVER_KEY,)
        before_srv = {k: v for k, v in original_servers.items() if k not in managed}
        after_srv = (
            {k: v for k, v in merged_servers.items() if k not in managed}
            if isinstance(merged_servers, dict)
            else {}
        )
        if before_srv != after_srv:
            return False, "merged TOML drifts into foreign MCP servers — file left untouched"
        return True, ""

    def _unregister_mcp_toml(self, target: Target) -> tuple[bool, str]:
        """Remove the pack-owned ``[mcp_servers.vesma]`` table.

        The TOML mirror of :meth:`unregister_mcp`: a table is removed only
        when its parsed entry passes the same ownership evidence check as
        the JSON engine (:meth:`_mcp_entry_is_ours`); foreign tables,
        unrelated config and everything outside the managed spans are
        preserved as data. The merged text is re-validated with
        ``tomllib`` before the atomic write.
        """
        cfg_path = target.mcp_config
        if cfg_path is None:  # unregister_mcp dispatch guarantees a path — fail closed
            return False, "target has no mcp_config path (unregister_mcp dispatch drift)"
        if not cfg_path.exists():
            return False, f"{cfg_path} does not exist — nothing to unregister"
        try:
            text = _read_user_text(cfg_path)
        except (OSError, UnicodeDecodeError) as exc:
            return False, f"cannot read {cfg_path}: {exc}"
        try:
            data = tomllib.loads(text) if text.strip() else {}
        except tomllib.TOMLDecodeError as exc:
            return False, f"cannot parse {cfg_path}: {exc}"
        servers = data.get(CODEX_MCP_ROOT)
        if not isinstance(servers, dict):
            return False, f"{cfg_path}: no [{CODEX_MCP_ROOT}] table — nothing to unregister"

        removed: list[str] = []
        kept_foreign: list[str] = []
        cuts: list[tuple[int, int]] = []
        for key in (MCP_SERVER_KEY,):
            entry = servers.get(key)
            if not isinstance(entry, dict):
                continue
            if not self._mcp_entry_is_ours(entry):
                kept_foreign.append(key)
                continue
            span = _toml_locate_table(text, f"{CODEX_MCP_ROOT}.{key}")
            if span is None:
                return False, (
                    f"{cfg_path}: [{CODEX_MCP_ROOT}.{key}] is not a plain TOML table "
                    "(inline or dotted form) — manual removal required"
                )
            cuts.append(span)
            removed.append(key)
        if not removed:
            note = "no vesma-owned MCP entry found"
            if kept_foreign:
                note += f" (foreign entry under {', '.join(kept_foreign)} kept untouched)"
            return False, note

        merged = text
        for start, end in sorted(cuts, reverse=True):
            merged = merged[:start] + merged[end:]

        ok, problem = self._validate_toml_merge(data, servers, merged)
        if not ok:
            return False, f"{cfg_path}: {problem}"
        try:
            _atomic_write_text(cfg_path, merged)
        except OSError as exc:
            return False, f"cannot write {cfg_path}: {exc}"
        note = f"MCP entry removed from {cfg_path}: {', '.join(removed)}"
        if kept_foreign:
            note += f"; foreign entry under {', '.join(kept_foreign)} kept untouched"
        return True, note

    # ── MCP: JSON-merge registration (zcode / agents) ─────────────────────────

    def _register_mcp_json(self, target: Target, *, vesma_bin: str | None) -> tuple[bool, str]:
        """Merge the ``vesma`` server entry into the target's JSON config.

        Additive-only (2026-12 split-brain incident, card 86cf6972): the
        setup entry form is written ONLY when the config has no ``vesma``
        entry yet. An existing entry — user-tuned, or the canon HTTP
        injector entry (ADR-0052) — is NEVER rewritten or downgraded: the
        old merge re-stamped ``type``/``command``/``args`` and injected
        local-store env defaults into whatever entry it found, silently
        switching harnesses onto a divergent local store. Now the existing
        entry is compared with the fresh form: byte-equal → honest no-op,
        drifted → one visible warning line. Unknown top-level keys and
        other MCP servers are preserved untouched; an entry under any
        other name is foreign data.

        Server-map shapes by format: ``zcode`` nests under
        ``mcp.servers``; ``opencode`` maps names directly under the
        top-level ``mcp``; ``vscode`` (the VS Code editor "Local harness"
        schema, upstream-deprecated — removal Feb 2027) uses a top-level
        ``servers`` map; every other JSON format (``agents`` et al.) uses
        the top-level ``mcpServers``. No shipped registry target uses the
        ``vscode`` format anymore (single-carrier, owner-ratified
        2026-12-08 — the editor surface is cleaned by
        :meth:`_remove_legacy_editor_mcp_entry`, never written); the shape
        stays supported for custom registries.
        """
        cfg_path = target.mcp_config
        if cfg_path is None:  # register_mcp dispatch guarantees a path — fail closed
            return False, "target has no mcp_config path (register_mcp dispatch drift)"
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
        except (OSError, json.JSONDecodeError) as exc:
            return False, f"cannot read {cfg_path}: {exc}"
        if not isinstance(data, dict):
            return False, f"{cfg_path}: expected a JSON object at top level"

        if target.mcp_format == "zcode":
            servers = data.setdefault("mcp", {}).setdefault("servers", {})
        elif target.mcp_format == "opencode":
            # OpenCode: the "mcp" key maps server names DIRECTLY to entries
            # ({"type": "local", "command": [...]}) — no "servers" level.
            servers = data.setdefault("mcp", {})
        elif target.mcp_format == "vscode":
            # VS Code editor ("Local harness") schema: a top-level "servers"
            # map — the shape scripts/mcp-setup.sh has always written. The
            # editor surface is upstream-deprecated (removal Feb 2027); the
            # merge stays additive per key (foreign servers preserved).
            servers = data.setdefault("servers", {})
        else:
            servers = data.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            return False, f"{cfg_path}: server map is not an object"

        existing = servers.get(MCP_SERVER_KEY)
        if not isinstance(existing, dict):
            existing = None
        if existing is not None:
            # Additive-only guard: never touch an existing vesma entry.
            # Compare with the form setup would mint today and warn on
            # drift — the file is not written at all on this path.
            fresh = (
                self._mcp_entry_opencode(vesma_bin)
                if target.mcp_format == "opencode"
                else self._mcp_entry(vesma_bin)
            )
            if existing == fresh:
                return True, (
                    f"vesma MCP entry in {cfg_path} already matches the setup form — "
                    "left untouched (additive-only)"
                )
            note = (
                f"WARNING: existing vesma MCP entry in {cfg_path} differs from the "
                "setup form — left untouched (additive-only); reconcile manually "
                "if the drift is unintended"
            )
            logger.warning("%s", note)
            return True, note

        servers[MCP_SERVER_KEY] = (
            self._mcp_entry_opencode(vesma_bin)
            if target.mcp_format == "opencode"
            else self._mcp_entry(vesma_bin)
        )

        try:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(cfg_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        except OSError as exc:
            return False, f"cannot write {cfg_path}: {exc}"
        return True, f"MCP server registered in {cfg_path}"

    # ── MCP: unregistration (SEC-major #2, ArchCom 2026-10-01) ─────────────────

    @staticmethod
    def _mcp_entry_is_ours(entry: Any) -> bool:
        """Evidence check that an MCP server entry was written by this pack.

        An entry is ours when its command resolves to the memory-server
        binary (``vesma`` basename) or its argv carries the
        ``mcp-server`` subcommand. A foreign entry that merely REUSES the
        ``vesma`` server key but points elsewhere does NOT match and is
        never touched by :meth:`unregister_mcp`.
        """
        if not isinstance(entry, dict):
            return False
        command = entry.get("command")
        argv: list[str] = []
        if isinstance(command, str):
            argv.append(command)
            argv.extend(str(a) for a in entry.get("args", []) if isinstance(a, str))
        elif isinstance(command, list):
            argv.extend(str(a) for a in command if isinstance(a, (str, int)))
        if not argv:
            return False
        exe = Path(argv[0]).name.lower()
        exe = exe.removesuffix(".exe")
        ours_bin = exe == "vesma"
        subcommand = "mcp-server" in argv[1:]
        return ours_bin or subcommand

    def unregister_mcp(self, target_name: str | None = None) -> tuple[bool, str]:
        """Remove the MCP server entry THIS pack registered (SEC-major #2).

        The reverse of :meth:`register_mcp` for JSON-merge targets (zcode,
        agents, cursor, claude-code, windsurf, opencode) and, via the TOML
        engine, the codex target. Ownership rules:

        * only the pack's server key (``vesma``) is considered;
        * a key is removed only when the entry passes the
          :meth:`_mcp_entry_is_ours` evidence check — a foreign tool that
          registered a server under the same key keeps its entry;
        * every other server entry and every other config key is preserved
          as data.

        The Pi target needs no unregistration here (its bridge extension is
        a stamped file removed by :meth:`uninstall`). Single-carrier
        (owner-ratified 2026-12-08): a target that declares
        ``mcp.disabled: true`` has no carrier config of its own — its legacy
        editor surface (``~/.config/Code/User/mcp.json``) is cleaned of the
        stale vesma entry instead (:meth:`_remove_legacy_editor_mcp_entry`).

        The plugin carrier (a bootstrap-plugin install under
        ``~/.vscode/agent-plugins/``, owner-ratified 2026-12-08) is never
        touched here either — it belongs to the plugin manager; only
        pack-owned user-config entries are removed.
        """
        target = self.targets.get(target_name) if target_name else None
        if target is not None and target.mcp_format == "codex":
            return self._unregister_mcp_toml(target)
        if target is not None and target.mcp_disabled:
            ok, note = self._remove_legacy_editor_mcp_entry()
            return ok, note
        if target is None or target.mcp_config is None or target.mcp_format in ("pi",):
            return False, "no JSON MCP registration known for this target — nothing to unregister"

        cfg_path = target.mcp_config
        if not cfg_path.exists():
            return False, f"{cfg_path} does not exist — nothing to unregister"
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return False, f"cannot read {cfg_path}: {exc}"
        if not isinstance(data, dict):
            return False, f"{cfg_path}: expected a JSON object at top level"

        if target.mcp_format == "zcode":
            mcp = data.get("mcp")
            servers = mcp.get("servers") if isinstance(mcp, dict) else None
        elif target.mcp_format == "opencode":
            servers = data.get("mcp") if isinstance(data.get("mcp"), dict) else None
        elif target.mcp_format == "vscode":
            # VS Code editor ("Local harness") schema: top-level "servers".
            servers = data.get("servers") if isinstance(data.get("servers"), dict) else None
        else:
            servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else None
        if servers is None:
            return False, f"{cfg_path}: no server map — nothing to unregister"

        removed: list[str] = []
        kept_foreign: list[str] = []
        for key in (MCP_SERVER_KEY,):
            if key not in servers:
                continue
            if self._mcp_entry_is_ours(servers[key]):
                del servers[key]
                removed.append(key)
            else:
                kept_foreign.append(key)
        if not removed:
            note = "no vesma-owned MCP entry found"
            if kept_foreign:
                note += f" (foreign entry under {', '.join(kept_foreign)} kept untouched)"
            return False, note

        # Drop now-empty containers so we do not leave structural litter.
        if target.mcp_format == "zcode":
            mcp = data.get("mcp")
            if isinstance(mcp, dict) and not mcp.get("servers"):
                mcp.pop("servers", None)
                if not mcp:
                    data.pop("mcp", None)
        elif target.mcp_format == "opencode":
            if isinstance(data.get("mcp"), dict) and not data["mcp"]:
                data.pop("mcp", None)
        elif target.mcp_format == "vscode":
            if isinstance(data.get("servers"), dict) and not data["servers"]:
                data.pop("servers", None)
        else:
            if isinstance(data.get("mcpServers"), dict) and not data["mcpServers"]:
                data.pop("mcpServers", None)

        try:
            _atomic_write_text(cfg_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        except OSError as exc:
            return False, f"cannot write {cfg_path}: {exc}"
        note = f"MCP entry removed from {cfg_path}: {', '.join(removed)}"
        if kept_foreign:
            note += f"; foreign entry under {', '.join(kept_foreign)} kept untouched"
        return True, note

    # ── MCP: single-carrier legacy-editor cleanup (2026-12-08) ────────────────

    def _remove_legacy_editor_mcp_entry(self, *, dry_run: bool = False) -> tuple[bool, str]:
        """Remove the pack's vesma key from the legacy editor ``mcp.json``.

        Single-carrier (owner-ratified 2026-12-08): the editor "Local
        harness" surface (:data:`LEGACY_VSCODE_MCP_CONFIG`, top-level
        ``servers`` — the shape the retired ``generic-copilot`` registration
        and ``mcp-setup.sh`` wrote) is no longer a registration carrier.
        Disabled targets (``mcp.disabled: true``) self-heal it: setup /
        update / unregister remove the stale vesma entry so the Copilot
        harness config stays the ONLY user-level carrier.

        Per-key removal, same ownership contract as :meth:`unregister_mcp`:
        only the ``vesma`` key, only on the :meth:`_mcp_entry_is_ours`
        evidence check; foreign servers are preserved as data; a now-empty
        ``servers`` map is dropped (same empty-container cleanup as the
        ``vscode`` unregistration branch); the rewrite is atomic.

        Returns ``(ok, note)``:

        * entry removed → ``(True, LEGACY_EDITOR_REMOVED_NOTE)``;
        * file or entry absent → ``(True, "no legacy entry")``;
        * the ``vesma`` key holds a foreign entry, or the file is
          unreadable/unwritable → ``(False, reason)`` — never touched.
        """
        cfg_path = _expand(str(LEGACY_VSCODE_MCP_CONFIG), self.home)
        if not cfg_path.exists():
            return True, "no legacy entry"
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return False, f"cannot read {cfg_path}: {exc}"
        if not isinstance(data, dict):
            return False, f"{cfg_path}: expected a JSON object at top level"
        servers = data.get("servers")
        if not isinstance(servers, dict) or MCP_SERVER_KEY not in servers:
            return True, "no legacy entry"
        if not self._mcp_entry_is_ours(servers[MCP_SERVER_KEY]):
            return False, (
                f"{cfg_path}: entry under '{MCP_SERVER_KEY}' is not vesma-owned "
                "— left untouched (single-carrier cleanup never touches foreign data)"
            )
        if not dry_run:
            del servers[MCP_SERVER_KEY]
            # Drop the now-empty container so we do not leave structural litter.
            if not servers:
                data.pop("servers", None)
            try:
                _atomic_write_text(cfg_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            except OSError as exc:
                return False, f"cannot write {cfg_path}: {exc}"
        return True, LEGACY_EDITOR_REMOVED_NOTE

    def _cleanup_disabled_legacy_mcp(
        self, target_name: str, result: DeployResult, *, dry_run: bool
    ) -> None:
        """Single-carrier cleanup leg for ``setup`` / ``update`` (self-healing).

        Mirrors the stamped-orphan doctrine: after deploy + orphan removal,
        a target that declares ``mcp.disabled: true`` has the stale vesma
        entry cleaned out of its legacy editor surface (the same per-key
        removal as :meth:`_remove_legacy_editor_mcp_entry`). One
        :class:`FileResult` row is appended per run — UPDATED on removal,
        CURRENT "already clean" when the surface carries no vesma entry
        (idempotent), SKIPPED with the reason when the file could not be
        touched honestly.
        """
        target = self.targets.get(target_name)
        if target is None or not target.mcp_disabled:
            return
        ok, note = self._remove_legacy_editor_mcp_entry(dry_run=dry_run)
        cfg_path = _expand(str(LEGACY_VSCODE_MCP_CONFIG), self.home)
        if ok and note == "no legacy entry":
            status, row_note = DeployStatus.CURRENT, "already clean"
        elif ok:
            status, row_note = DeployStatus.UPDATED, note
        else:
            status, row_note = DeployStatus.SKIPPED, note
        result.files.append(
            FileResult(
                source=Path("<legacy-editor-mcp>"),
                destination=cfg_path,
                status=status,
                note=row_note,
            )
        )

    def _mcp_entry(self, vesma_bin: str | None) -> dict[str, Any]:
        """Build the FRESH stdio server entry for a NEW registration.

        Additive-only contract (2026-12 split-brain incident, card
        86cf6972): this shape is minted only when the target config has no
        ``vesma`` entry — callers must never merge or rewrite an existing
        entry with it (:meth:`_register_mcp_json` compares and warns
        instead). Env defaults mirror ``mcp-setup.sh``:
        ``<home>/.vesma/{data,vault}`` (the canonical store home; renamed
        together with the store move).
        """
        return {
            "type": "stdio",
            "command": self._resolve_server_bin(vesma_bin),
            "args": ["mcp-server"],
            "env": self._mcp_env_defaults(),
        }

    def _resolve_server_bin(self, vesma_bin: str | None) -> str:
        """Explicit bin > ``which`` > the installer's well-known venv path."""
        return vesma_bin or shutil.which("vesma") or str(self.home / ".vesma/venv/bin/vesma")

    def _mcp_env_defaults(self) -> dict[str, str]:
        """Env defaults shared by every MCP entry shape (mirror mcp-setup.sh)."""
        return {
            "VESMA_DATA_DIR": str(self.home / ".vesma/data"),
            "VESMA_VAULT__VAULT_PATH": str(self.home / ".vesma/vault"),
        }

    def _mcp_entry_opencode(self, vesma_bin: str | None) -> dict[str, Any]:
        """Build the FRESH OpenCode local server entry for a NEW registration.

        Additive-only contract: minted only when the target config has no
        ``vesma`` entry (see :meth:`_mcp_entry`).

        Shape (OpenCode ``opencode.json``): ``{"type": "local", "command":
        ["vesma", "mcp-server"], "enabled": true, "environment": {...}}`` —
        the command is ONE argv array (unlike the split ``command``/``args``
        of the ``mcpServers`` formats) and env vars ride the ``environment``
        key. Env defaults mirror :meth:`_mcp_entry`.
        """
        return {
            "type": "local",
            "command": [self._resolve_server_bin(vesma_bin), "mcp-server"],
            "enabled": True,
            "environment": self._mcp_env_defaults(),
        }

    # ── MCP: legacy script registration (VS Code) ─────────────────────────────

    def _register_mcp_script(self, vesma_bin: str | None = None) -> tuple[bool, str]:
        """Invoke ``mcp-setup.sh`` to register the MCP server in VS Code.

        Returns ``(success, note)``. This is a thin wrapper — the heavy
        lifting lives in the shell script. We call it rather than reimplement
        the JSON merging to avoid drift.
        """
        import subprocess  # nosec B404 — used for trusted local mcp-setup.sh, not untrusted input

        script = self._find_mcp_setup_script()
        if script is None:
            return False, "mcp-setup.sh not found (not in wheel, not in source tree)"

        cmd: list[str] = ["bash", str(script)]
        if vesma_bin:
            cmd += ["--command", vesma_bin]

        try:
            proc = subprocess.run(  # nosec B603 — runs trusted local mcp-setup.sh with list args
                cmd,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except FileNotFoundError as exc:
            return False, f"bash not available: {exc}"
        except subprocess.TimeoutExpired:
            return False, "mcp-setup.sh timed out after 60s"

        if proc.returncode == 0:
            return True, "MCP server registered"
        return False, f"mcp-setup.sh exited {proc.returncode}: {proc.stderr.strip()[:200]}"

    # ── Full setup ─────────────────────────────────────────────────────────────

    def setup(
        self,
        target_name: str,
        *,
        dry_run: bool = False,
        register_mcp: bool = True,
        vesma_bin: str | None = None,
    ) -> DeployResult:
        """Unified setup: deploy files + register MCP + verify summary.

        This is the single entry point per owner request — ``vesma
        integration setup`` calls this for each detected target.

        Self-healing (2026-12 vscode-structure-drift wave): after deploying,
        the SAME stamped-orphan removal as ``update`` runs for the target
        (:meth:`_remove_orphans`). ``setup`` is the documented (re-)entry
        point — re-running it after a rename or a layout switch (e.g. the
        copilot target's flat→nested skills move) must not accumulate
        duplicates of files the pack no longer deploys. The safety contract
        is the update() one: only files carrying the current-generation
        ``vesma-integration`` stamp that are NOT destinations of the current
        pack are removed (legacy mnemos-stamped and unstamped user files are
        never touched; freshly deployed pack destinations are protected via
        :meth:`_target_expected_dests`).

        Single-carrier (owner-ratified 2026-12-08): a target that declares
        ``mcp.disabled: true`` additionally gets the legacy-editor cleanup
        leg (:meth:`_cleanup_disabled_legacy_mcp`) — the stale vesma entry
        is removed from the deprecated editor ``mcp.json`` so the harness
        config stays the only user-level carrier.

        Carrier-skills (2026-12-14): with a live vesma plugin carrier the
        skills leg of ``deploy`` is skipped and stamped flat copies are
        swept (:meth:`_skip_carrier_skills`) — re-running setup can no
        longer resurrect the flat duplicate layer beside the carrier (the
        zcode cache carrier for the zcode-family targets; 6.23.3 also the
        VS Code agent-plugins carrier for the ``agents`` compat layer).
        """
        result = self.deploy(target_name, dry_run=dry_run)
        # Self-heal: clear stamped orphans the pack no longer deploys
        # (same engine as update() — deploy first, then clean).
        self._remove_orphans(target_name, result, dry_run=dry_run)

        if register_mcp and not dry_run:
            ok, note = self.register_mcp(target_name=target_name, vesma_bin=vesma_bin)
            result.mcp_registered = ok
            result.mcp_note = note
            if note in (PLUGIN_CARRIER_MCP_NOTE, ZCODE_CARRIER_MCP_NOTE):
                # Carrier-owned MCP surface (single-carrier skip). A1
                # redirect-refresh: when an OWNING face is stale the skip
                # is NOT silently fresh (review F2) — the zcode-family
                # MCP surface is owned by the zcode-cache face, the
                # copilot harness skip fires on any hub face — a
                # redirect row rides the result per redirecting face so
                # the CLI layer gates with the owning-channel command
                # (never auto-executed in Phase 1).
                owning_faces = (
                    frozenset({"zcode-cache"})
                    if note == ZCODE_CARRIER_MCP_NOTE
                    else ALL_CARRIER_FACES
                )
                _, redirect_sightings = self._carrier_state_for_faces(owning_faces)
                for sighting in redirect_sightings:
                    result.redirects.append(self._carrier_redirect(target_name, "mcp", sighting))

        # Single-carrier self-heal: a disabled target cleans the stale vesma
        # entry out of the legacy editor mcp.json (owner-ratified 2026-12-08).
        self._cleanup_disabled_legacy_mcp(target_name, result, dry_run=dry_run)

        return result


def detect_all(config: TargetsConfig | None = None) -> list[Target]:
    """Return all detected targets (convenience for CLI)."""
    cfg = config or load_targets()
    return list(cfg.detected())


def deployable_targets(config: TargetsConfig | None = None) -> Sequence[str]:
    """Return names of all targets defined in the config."""
    cfg = config or load_targets()
    return [t.name for t in cfg.targets]


# ── Engine manifest (memory-switch protocol MS-0, ADR-0034) ──────────────────


def load_engine_manifest(pack_root: Path | None = None) -> dict[str, Any]:
    """Load and validate the shipped engine manifest (ADR-0034, MS-0).

    The manifest (``integrations/engine-manifest.yaml``) is the engine-side
    identity card for the memory-switch protocol — generalized from the
    Hermes ``plugin.yaml``. It is a PLAIN pack file: it ships inside the
    wheel (the ``integrations/`` force-include) but describes the ENGINE,
    so it is deliberately never deployed into harness directories.

    The ``version`` field is NOT hardcoded in the YAML: this loader injects
    the runtime package version (``vesma.__version__``) so the manifest
    can never drift from the installed engine.

    Args:
        pack_root: Explicit pack root. Defaults to the same resolution the
            IntegrationManager uses (source tree → wheel → upward search).

    Returns:
        The validated manifest dict with ``version`` injected.

    Raises:
        FileNotFoundError: if the manifest is not shipped.
        ValueError: if required keys are missing or a declared precedence
            mode is not a recognized value.
    """
    root = pack_root or IntegrationManager._default_pack_root()
    path = root / ENGINE_MANIFEST_NAME
    if not path.is_file():
        raise FileNotFoundError(f"engine manifest not found: {path}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{ENGINE_MANIFEST_NAME}: expected a mapping at top level")

    required = ("name", "capabilities", "mcp", "precedence_modes", "attach_points")
    missing = [key for key in required if key not in raw]
    if missing:
        raise ValueError(f"{ENGINE_MANIFEST_NAME}: missing required keys: {', '.join(missing)}")

    # Single source of truth for the engine version is the package.
    import vesma

    raw["version"] = vesma.__version__

    modes = raw["precedence_modes"]
    if not isinstance(modes, list) or not modes:
        raise ValueError(f"{ENGINE_MANIFEST_NAME}: 'precedence_modes' must be a non-empty list")
    for mode in modes:
        if mode not in PRECEDENCE_MODES_KNOWN:
            known = ", ".join(sorted(PRECEDENCE_MODES_KNOWN))
            raise ValueError(
                f"{ENGINE_MANIFEST_NAME}: unknown precedence mode {mode!r} (known: {known})"
            )

    if not isinstance(raw["capabilities"], list) or not raw["capabilities"]:
        raise ValueError(f"{ENGINE_MANIFEST_NAME}: 'capabilities' must be a non-empty list")
    if not isinstance(raw["attach_points"], dict) or not raw["attach_points"]:
        raise ValueError(f"{ENGINE_MANIFEST_NAME}: 'attach_points' must be a non-empty mapping")
    if not isinstance(raw["mcp"], dict) or not raw["mcp"]:
        raise ValueError(f"{ENGINE_MANIFEST_NAME}: 'mcp' must be a non-empty mapping")

    return raw
