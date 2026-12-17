"""Card cfe784f4 — the vendored canon schemas speak the 6.0 tag canon.

``integrations/schemas/*.schema.json`` still described the tag convention
with the LEGACY ``mnemos:<subtype>`` prefix (pre-rename drift) and taught
self-authoring the ``agent:`` tag — both retired. This suite pins:

1. no legacy ``mnemos:<subtype>`` prefix anywhere in the vendored schemas
   (``mnemos:no-federate`` is BYTE-STABLE FOREVER as the exclusion marker —
   its mentions, if any, are the exception and stay);
2. the ``vesma:<subtype>`` canon prefix is present per record type;
3. the two-layer convention: the agent-tag description says the tag is
   minted by the server from the token — never authored by the caller;
4. every file stays valid JSON (descriptions are prose, the documents are
   machine-read).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

SCHEMAS_DIR = Path(__file__).resolve().parent.parent / "integrations" / "schemas"

#: filename → the canon vesma:<subtype> its tags description must carry.
RECORD_SCHEMAS: dict[str, str] = {
    "checkpoint.schema.json": "vesma:checkpoint",
    "decision.schema.json": "vesma:decision",
    "report.schema.json": "vesma:session",
    "task.schema.json": "vesma:open-question",
}


def _load(name: str) -> dict[str, Any]:
    return json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))


def _tags_description(schema: dict[str, Any]) -> str:
    return schema["properties"]["tags"]["description"]


class TestVendoredCanonSchemas:
    @pytest.mark.parametrize("name", list(RECORD_SCHEMAS))
    def test_valid_json(self, name: str) -> None:
        assert _load(name)["title"]

    @pytest.mark.parametrize("name", list(RECORD_SCHEMAS))
    def test_no_legacy_subtype_prefix(self, name: str) -> None:
        """No ``mnemos:<subtype>`` left — except the byte-stable
        no-federate marker, which is not a subtype spelling."""
        text = json.dumps(_load(name), ensure_ascii=False)
        for token in text.split():
            assert token == "mnemos:no-federate" or "mnemos:" not in token, (
                f"{name}: legacy mnemos:* spelling survived: {token}"
            )

    @pytest.mark.parametrize("name,subtype", sorted(RECORD_SCHEMAS.items()))
    def test_canon_subtype_is_vesma_prefixed(self, name: str, subtype: str) -> None:
        assert subtype in _tags_description(_load(name))

    @pytest.mark.parametrize("name", list(RECORD_SCHEMAS))
    def test_agent_tag_is_server_minted(self, name: str) -> None:
        """The two-layer convention (ADR-0050 addendum): the agent: tag is
        minted by the server from the token — the caller never authors it.

        NOTE (W2, archcom 149def1f): the pack canon texts (block, skills,
        prompts) were re-dicted to "author YOUR OWN agent:<slug>" — the
        server actually VALIDATES a client-authored tag and never mints
        one (tools audit D-1). These VENDORED canon schemas keep the old
        wording because they are byte-pinned to
        ``SCHEMAS_SOURCE_PIN`` (vesma-canon@canon-v1.0.1, SHA-256) — a
        local edit breaks the deploy fail-closed. The doctrine flip here
        needs a canon re-vendor under a new canon tag (a release-wave
        act), tracked in the W2 report as out-of-scope."""
        desc = _tags_description(_load(name))
        assert "minted by the server from the token" in desc
        assert "do NOT author it yourself" in desc


# ── Pack-independence pins (card 4681565d) ────────────────────────────────────
#
# The pack's own agents (``integrations/agents/``) are vesma-branded and
# harness-independent: they name the vesma MCP tools and the pack's own
# skills, never an external workflow framework, plugin ecosystem, or a
# foreign file-memory layout. Owner directive 2026-12-11 (п.4): «vesma —
# независимый инструмент, не должны зависеть от внешних вроде GCW».

AGENTS_DIR = Path(__file__).resolve().parent.parent / "integrations" / "agents"

#: (pattern, reason) — case-insensitive, scanned against every pack agent
#: file. Adding a legitimate mention later is a CONSCIOUS pin change: the
#: failure message names the reason so the author must argue the case.
FORBIDDEN_IN_PACK_AGENTS: tuple[tuple[str, str], ...] = (
    (r"gcw", "external workflow-framework branding"),
    (r"copilot", "external harness branding"),
    (r"cursor", "external harness branding"),
    (r"windsurf", "external harness branding"),
    (r"codex", "external harness branding"),
    (r"claude", "external harness branding"),
    (r"opencode", "external harness branding"),
    (r"hermes", "external harness branding"),
    (r"mnemos", "pre-rename brand; the pack is vesma-branded"),
    (r"MEMORY\.md", "a foreign file-memory layout — the store is server-side"),
    (r"a2a", "external routing infrastructure"),
    (r"chief\s+of\s+staff", "external role naming"),
)


class TestPackAgentIndependence:
    def test_pack_agents_present(self) -> None:
        names = {p.stem for p in AGENTS_DIR.glob("*.md")}
        assert {"vesma-curator", "vesma-processor"} <= names

    @pytest.mark.parametrize("stem", ["vesma-curator", "vesma-processor"])
    def test_frontmatter_contract(self, stem: str) -> None:
        text = (AGENTS_DIR / f"{stem}.md").read_text(encoding="utf-8")
        assert text.startswith("---\n")
        assert f"name: {stem}" in text
        assert "description:" in text
        assert "tools:" in text

    @pytest.mark.parametrize("stem", ["vesma-curator", "vesma-processor"])
    def test_tools_are_vesma_mcp_only(self, stem: str) -> None:
        """The tool profile speaks the vesma MCP surface — the pack's own
        contract, no foreign tool names in the profile."""
        import yaml as _yaml

        text = (AGENTS_DIR / f"{stem}.md").read_text(encoding="utf-8")
        frontmatter = text.split("---\n")[1]
        data = _yaml.safe_load(frontmatter)
        tools = data["tools"]
        assert tools, f"{stem}: empty tools profile"
        assert all(str(t).startswith("mcp__vesma__") for t in tools), tools

    def test_no_external_branding(self) -> None:
        for path in sorted(AGENTS_DIR.glob("*.md")):
            text = path.read_text(encoding="utf-8")
            for pattern, reason in FORBIDDEN_IN_PACK_AGENTS:
                assert not re.search(pattern, text, re.IGNORECASE), (
                    f"{path.name}: {reason} — pattern {pattern!r} found"
                )

    def test_curator_teaches_two_layer_tag_contract(self) -> None:
        """The curator executes the ACTUAL contract (the D-1 inversion
        fixed, tools-audit bf04e174): agent: tags on write surfaces are
        AUTHORED by the caller (own token slug — the server validates and
        does NOT mint on vesma_add); checkpoints are the one server-minted
        exception (the save boundary); the role travels via the
        specialist parameter — never authored into the identity tag."""
        text = (AGENTS_DIR / "vesma-curator.md").read_text(encoding="utf-8")
        assert "AUTHORED BY" in text
        assert "YOUR OWN slug" in text
        assert "does NOT mint the tag on `vesma_add`" in text
        assert 'specialist="vesma-curator"' in text
        # The D-1 inversion («the server mints it — never author») must
        # never return: it broke every add with the missing-agent-tag
        # refusal class (43 live refusals, audit 2026-12-14) under
        # ADR-0050 enforcement.
        assert "minted by the SERVER" not in text
        assert "never author an `agent:` tag yourself" not in text
        assert "agent:vesma" not in text

    def test_processor_is_read_only(self) -> None:
        """The processor monitors; its only mutation is the explicit
        vesma_reprocess drain. No add/tags surfaces in its profile."""
        import yaml as _yaml

        text = (AGENTS_DIR / "vesma-processor.md").read_text(encoding="utf-8")
        frontmatter = text.split("---\n")[1]
        tools = _yaml.safe_load(frontmatter)["tools"]
        assert "mcp__vesma__vesma_add" not in tools
        assert "mcp__vesma__vesma_tags" not in tools
        assert "mcp__vesma__vesma_reprocess" in tools


# ── Pack-texts independence tier (card 4681565d) ─────────────────────────────
#
# The wider integration pack texts (instructions, skills, prompts, the
# always-on block) name HARNESSES freely (they are deploy targets — the
# tool-name resolution section must teach the harness prefixes), but they
# must not brand any external PACK. Scanned separately from the agents
# tier: pack texts legitimately discuss legacy alias prefixes; they never
# name a foreign workflow framework.

PACK_TEXT_DIRS: tuple[str, ...] = (
    "instructions",
    "skills",
    "prompts",
    "agents_md",
)

FORBIDDEN_IN_PACK_TEXTS: tuple[tuple[str, str], ...] = (
    (r"gcw", "external workflow-framework branding"),
    (r"general\s+coding\s+workflow", "external workflow-framework name"),
)

#: One harness's workspace-memory layout. The pack is harness-neutral: it never
#: prescribes where a harness keeps its memory (harness paths belong in the
#: deploy map, ``targets.yaml``).
HARNESS_MEMORY_LAYOUT_RE = re.compile(r"\.copilot/")

#: A backticked hyphenated name in a pack text that is NOT something the pack
#: ships must be on this list — tag subtypes / record fields, and the MCP
#: server name the tool-name resolution section cites as a namespacing
#: example. Adding a name here is a CONSCIOUS decision, like the agents tier.
PACK_TEXT_NAME_ALLOWLIST: frozenset[str] = frozenset(
    {"a2a-orchestrator", "bug-pattern", "in-progress", "open-question"}
)

#: ``<name>`` where name is lowercase-hyphenated — the shape a skill reference
#: takes in pack prose. Tool names (``vesma_add``) and paths never match.
_HYPHENATED_NAME_RE = re.compile(r"`([a-z][a-z0-9]*(?:-[a-z0-9]+)+)`")


def _integrations_root() -> Path:
    return Path(__file__).resolve().parent.parent / "integrations"


def _shipped_pack_names() -> set[str]:
    """Skills + instructions + agents this pack ships, by reference name."""
    base = _integrations_root()
    names = {p.stem for p in (base / "skills").glob("*.md")}
    instructions = (base / "instructions").glob("*.instructions.md")
    names |= {p.name.removesuffix(".instructions.md") for p in instructions}
    names |= {p.stem for p in (base / "agents").glob("*.md")}
    return names


def _pack_text_files() -> list[tuple[str, Path]]:
    base = _integrations_root()
    return [
        (dirname, path)
        for dirname in PACK_TEXT_DIRS
        for path in sorted((base / dirname).rglob("*.md"))
    ]


class TestPackTextsIndependence:
    @pytest.mark.parametrize("dirname", PACK_TEXT_DIRS)
    def test_no_external_pack_branding(self, dirname: str) -> None:
        base = _integrations_root() / dirname
        for path in sorted(base.rglob("*.md")):
            text = path.read_text(encoding="utf-8")
            for pattern, reason in FORBIDDEN_IN_PACK_TEXTS:
                assert not re.search(pattern, text, re.IGNORECASE), (
                    f"{dirname}/{path.name}: {reason} — pattern {pattern!r} found"
                )

    @pytest.mark.parametrize("dirname", PACK_TEXT_DIRS)
    def test_no_harness_memory_layout(self, dirname: str) -> None:
        base = _integrations_root() / dirname
        for path in sorted(base.rglob("*.md")):
            text = path.read_text(encoding="utf-8")
            assert not HARNESS_MEMORY_LAYOUT_RE.search(text), (
                f"{dirname}/{path.name}: a harness-specific memory layout in a "
                "harness-neutral pack text"
            )

    def test_no_skill_the_pack_does_not_ship(self) -> None:
        """Every skill-shaped name a pack text routes to is something THIS
        pack ships. Routing to another pack's skill is the dependency the
        independence directive removes: on a harness without that pack the
        step points at nothing."""
        shipped = _shipped_pack_names()
        dangling: list[str] = []
        for dirname, path in _pack_text_files():
            text = path.read_text(encoding="utf-8")
            for name in _HYPHENATED_NAME_RE.findall(text):
                if name not in shipped and name not in PACK_TEXT_NAME_ALLOWLIST:
                    dangling.append(f"{dirname}/{path.name}: {name}")
        assert not dangling, (
            "pack texts reference names the pack does not ship "
            f"(extend PACK_TEXT_NAME_ALLOWLIST only with a reason): {dangling}"
        )
