"""W2 lax attribution (archcom 149def1f) — the read/attribution surfaces.

Decision under test: "strict on writes, lax on reads/attribution". The
tools audit found 209 refusals of the "foreign agent name" class on
``vesma_assemble_context`` / ``vesma_save_context`` (harnesses hardcoding
their specialist role into the ``agent`` argument) and a dead
specialist hint on surfaces whose schema has no such parameter.

Layers covered here:

* **Lax assemble** — a foreign declared agent resolves to the token
  identity; the result carries ``stats.identity_substitution`` evidence;
  no substitution keeps the result shape byte-identical (no key); the
  EFFECTIVE identity feeds the pipeline (the strict CCR issuer gate
  never weakens).
* **Lax save_context** — a foreign declared agent is attributed to the
  token identity, routed through the specialist mint as a ROLE, and
  kept in the audit trail (declared + used) via the server-minted
  ``checkpoint_agent_declared`` stamp. Explicit specialist wins; an
  invalid declared slug degrades to a logged skip; off-plane unchanged;
  the session→agent binding stays a refusal (a separate class).
* **Hint gating** — the specialist hint rides ONLY the surfaces whose
  inputSchema declares ``specialist``, pinned against the LIVE manifest.
* **Strict pins** — lax removes NO strict case: add/update/import tag
  mints, compress/context_rewrite/hooks owner args, the import
  downgrade, row ownership.
* **Strip class** — the new stamp is server-minted (client add/update
  cannot forge or rewrite it), same mint-protection class as its
  siblings.
* **REST plane** — untouched by construction: ``POST /context/assemble``
  (api/main.py) threads ``req.agent`` straight into the manager with no
  identity concept on that plane; the lax substitution lives ONLY in
  the MCP dispatch (the REST tests in test_assemble_context.py staying
  green is the behavioral pin).
* **CCR marker** — new markers embed the CURRENT tool spelling
  (``vesma_retrieve``); legacy 5.x ``mnemos_retrieve`` markers still
  parse (no stranding).

The local CLI / stdio plane is pinned by the ``identity=None`` legs: no
test here may observe a behavioral change off the /mcp plane.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from vesma.config import Settings
from vesma.manager import MemoryManager
from vesma.mcp_namespace import (
    McpIdentity,
    current_identity,
    reset_request_identity,
    set_request_identity,
)
from vesma.models import MemoryCreate, MemorySource

# ---------------------------------------------------------------------------
# Shared fixtures (the test_mcp_namespace.py conventions, self-contained)
# ---------------------------------------------------------------------------


def _base_settings(tmp: Path) -> Settings:
    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        embedding={"provider": "onnx"},
        scanner={"enabled": False},  # no daemon thread per test
    )
    settings.resolve_paths()
    return settings


@pytest.fixture
def store_factory(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Build isolated MemoryManagers wired into the ``mcp_server`` singleton."""
    from vesma import mcp_server

    built: list[MemoryManager] = []

    def _factory(settings: Settings) -> MemoryManager:
        mgr = MemoryManager(settings)
        mock_embedder = MagicMock()
        mock_embedder.embed.return_value = [0.1] * 384
        mgr._embedder = mock_embedder
        built.append(mgr)
        mcp_server._manager = mgr
        return mgr

    yield _factory
    mcp_server._manager = None
    for mgr in built:
        mgr.close()


@contextmanager
def mcp_identity(agent: str, jti: str = "jti-w2") -> Iterator[McpIdentity]:
    """The gate's set/reset discipline (sync — the contextvar ops are sync)."""
    token = set_request_identity(McpIdentity(agent_id=agent, jti=jti))
    try:
        yield current_identity()
    finally:
        reset_request_identity(token)


async def _dispatch(name: str, arguments: dict[str, Any]) -> Any:
    from vesma import mcp_server

    return await mcp_server._dispatch(name, arguments)


async def _call_tool_text(name: str, arguments: dict[str, Any]) -> str:
    """Full ``call_tool`` path — the loud-violation rendering included."""
    from vesma import mcp_server

    result = await mcp_server.call_tool(name, arguments)
    return result[0].text


def _owner_tag(tags: list[str]) -> str:
    return next((t[len("agent:") :] for t in tags if t.startswith("agent:")), "")


def _run(coro: Any) -> Any:
    return asyncio.new_event_loop().run_until_complete(coro)


# ---------------------------------------------------------------------------
# Lax assemble
# ---------------------------------------------------------------------------


class TestLaxAssemble:
    def test_foreign_agent_assembles_with_evidence(self, store_factory: Any) -> None:
        """The audit's 209-refusal class: agent='tech-lead' under token
        'harness-a' — SUCCESS with the substitution evidence in stats."""
        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            result = _run(
                _dispatch(
                    "vesma_assemble_context",
                    {"session": "s-1", "project": "lax-wave", "agent": "tech-lead"},
                )
            )
        assert isinstance(result, dict)
        assert "error" not in result
        assert result["stats"]["identity_substitution"] == {
            "declared": "tech-lead",
            "used": "harness-a",
        }

    def test_no_substitution_keeps_result_shape(self, store_factory: Any) -> None:
        """Own agent (or absent agent) — no substitution, no evidence key
        (the additive-key-only-on-its-path discipline, stats.repo_map
        style)."""
        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            own = _run(
                _dispatch(
                    "vesma_assemble_context",
                    {"session": "s-2", "project": "lax-wave", "agent": "harness-a"},
                )
            )
            absent = _run(
                _dispatch("vesma_assemble_context", {"session": "s-3", "project": "lax-wave"})
            )
        for result in (own, absent):
            assert isinstance(result, dict) and "error" not in result
            assert "identity_substitution" not in result["stats"]

    def test_effective_identity_feeds_the_pipeline(self, store_factory: Any) -> None:
        """The CCR issuer gate (ccr.validate_markers) validates against the
        agent the PIPELINE sees — proven by spying on the manager call:
        it must receive the token identity, never the declared role."""
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        seen: dict[str, Any] = {}
        original = mgr.assemble_context

        def spy_assemble(**kwargs: Any) -> dict[str, Any]:
            seen["agent"] = kwargs.get("agent")
            return original(**kwargs)

        mgr.assemble_context = spy_assemble  # type: ignore[method-assign]
        with mcp_identity("harness-a"):
            _run(
                _dispatch(
                    "vesma_assemble_context",
                    {"session": "s-4", "project": "lax-wave", "agent": "tech-lead"},
                )
            )
        assert seen["agent"] == "harness-a"

    def test_off_plane_foreign_agent_passthrough(self, store_factory: Any) -> None:
        """Off-plane (stdio/CLI, identity=None) the argument passes through
        untouched — the pre-W2 contract, no evidence key."""
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        seen: dict[str, Any] = {}
        original = mgr.assemble_context

        def spy_assemble(**kwargs: Any) -> dict[str, Any]:
            seen["agent"] = kwargs.get("agent")
            return original(**kwargs)

        mgr.assemble_context = spy_assemble  # type: ignore[method-assign]
        result = _run(
            _dispatch(
                "vesma_assemble_context",
                {"session": "s-5", "project": "lax-wave", "agent": "whoever"},
            )
        )
        assert "error" not in result
        assert seen["agent"] == "whoever"
        assert "identity_substitution" not in result["stats"]

    def test_non_string_agent_clean_error(self, store_factory: Any) -> None:
        """Boundary guard: a non-str agent is a clean error dict, not a
        TypeError from inside the substitution."""
        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            result = _run(
                _dispatch(
                    "vesma_assemble_context",
                    {"session": "s-6", "project": "lax-wave", "agent": 12345},
                )
            )
        assert result == {"error": "agent must be a string when provided"}


# ---------------------------------------------------------------------------
# Lax save_context
# ---------------------------------------------------------------------------


class TestLaxSaveContext:
    def test_foreign_declared_saves_under_identity_with_role(self, store_factory: Any) -> None:
        """The canonical audit case: agent='tech-lead' under token
        'harness-a' → checkpoint owned by harness-a, specialist:tech-lead
        minted from the declared role, audit stamp keeps BOTH names."""
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            text = _run(
                _dispatch(
                    "vesma_save_context",
                    {
                        "project": "lax-wave",
                        "goals": "declared role checkpoint",
                        "agent": "tech-lead",
                    },
                )
            )
        assert "✅" in text
        recalled = mgr.recall_context(project="lax-wave", limit=5)
        assert len(recalled) == 1
        mem = recalled[0]
        assert _owner_tag(mem.tags) == "harness-a"
        assert "specialist:tech-lead" in mem.tags
        assert mem.metadata["checkpoint_agent"] == "harness-a"
        assert mem.metadata["checkpoint_agent_declared"] == "tech-lead"

    def test_explicit_specialist_wins_declared_goes_to_audit(self, store_factory: Any) -> None:
        """An explicit specialist parameter beats the declared-name
        inference; the declared value still rides the audit stamp."""
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            _run(
                _dispatch(
                    "vesma_save_context",
                    {
                        "project": "lax-wave",
                        "goals": "explicit specialist checkpoint",
                        "agent": "tech-lead",
                        "specialist": "qa-engineer",
                    },
                )
            )
        mem = mgr.recall_context(project="lax-wave", limit=5)[0]
        assert "specialist:qa-engineer" in mem.tags
        assert not any(t.startswith("specialist:tech-lead") for t in mem.tags)
        assert mem.metadata["checkpoint_agent_declared"] == "tech-lead"

    def test_invalid_declared_slug_degrades_gracefully(self, store_factory: Any) -> None:
        """A junk declared value must NOT re-create the refusal class: the
        checkpoint still saves under the token identity, the mint is
        skipped (logged), the audit stamp records what was declared."""
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            text = _run(
                _dispatch(
                    "vesma_save_context",
                    {
                        "project": "lax-wave",
                        "goals": "junk declared name",
                        "agent": "Not A Role!",
                    },
                )
            )
        assert "✅" in text
        mem = mgr.recall_context(project="lax-wave", limit=5)[0]
        assert _owner_tag(mem.tags) == "harness-a"
        assert not any(t.startswith("specialist:") for t in mem.tags)
        # sanitized (whitespace collapsed) + capped audit value
        assert mem.metadata["checkpoint_agent_declared"] == "Not A Role!"

    def test_own_agent_no_stamp(self, store_factory: Any) -> None:
        """No substitution — no declared stamp (the audit rider exists only
        on the substitution path)."""
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            _run(
                _dispatch(
                    "vesma_save_context",
                    {
                        "project": "lax-wave",
                        "goals": "own identity checkpoint",
                        "agent": "harness-a",
                    },
                )
            )
        mem = mgr.recall_context(project="lax-wave", limit=5)[0]
        assert _owner_tag(mem.tags) == "harness-a"
        assert "checkpoint_agent_declared" not in mem.metadata

    def test_off_plane_foreign_unchanged(self, store_factory: Any) -> None:
        """Off-plane the foreign agent argument keeps its pre-W2 meaning:
        the checkpoint is owned by the DECLARED value, no stamp."""
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        text = _run(
            _dispatch(
                "vesma_save_context",
                {"project": "lax-wave", "goals": "local foreign owner", "agent": "legacy-cli"},
            )
        )
        assert "✅" in text
        mem = mgr.recall_context(project="lax-wave", limit=5)[0]
        assert _owner_tag(mem.tags) == "legacy-cli"
        assert "checkpoint_agent_declared" not in mem.metadata

    def test_session_binding_survives_substitution(self, store_factory: Any) -> None:
        """Substitution happens BEFORE the session→agent binding check, so
        a harness whose declared name differs but whose identity owns the
        session still saves; a session bound to a DIFFERENT identity stays
        a refusal (the separate class the W2 decision does not touch)."""
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        from vesma.manager import SessionAgentMismatchError

        # bind the session to the token identity via a lax call
        with mcp_identity("harness-a"):
            _run(
                _dispatch(
                    "vesma_save_context",
                    {
                        "project": "lax-wave",
                        "goals": "bind then lax-save same session",
                        "session": "bind-s1",
                        "agent": "tech-lead",
                    },
                )
            )
            # same session, again with a declared role — lax resolves to
            # harness-a, binding holds
            text = _run(
                _dispatch(
                    "vesma_save_context",
                    {
                        "project": "lax-wave",
                        "goals": "second lax save on bound session",
                        "session": "bind-s1",
                        "agent": "tech-lead",
                    },
                )
            )
            assert "✅" in text
        # a foreign identity claiming the bound session is STILL refused
        with mcp_identity("harness-b"), pytest.raises(SessionAgentMismatchError):
            mgr.save_checkpoint(
                {"goals": "hijack attempt"},
                project="lax-wave",
                agent="harness-b",
                session="bind-s1",
            )


# ---------------------------------------------------------------------------
# Hint gating
# ---------------------------------------------------------------------------


class TestHintGating:
    def test_surface_set_matches_live_manifest(self) -> None:
        """THE pin: the static set equals the schema-derived set of surfaces
        whose inputSchema declares ``specialist`` — a schema change without
        a constant update fails here."""
        from vesma import mcp_server

        tools = asyncio.new_event_loop().run_until_complete(mcp_server._canonical_tools())
        derived = {
            t.name
            for t in tools
            if isinstance(t.input_schema, dict)
            and "specialist" in (t.input_schema.get("properties") or {})
        }
        assert derived == mcp_server._SPECIALIST_PARAM_SURFACES

    def test_hint_present_on_add_foreign_tag(self, store_factory: Any) -> None:
        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            text = _run(
                _call_tool_text(
                    "vesma_add",
                    {
                        "content": "hint-on body",
                        "tags": ["project:lax-wave", "agent:other-agent", "vesma:learning"],
                    },
                )
            )
        assert "Namespace violation" in text
        assert "Hint: to record yourself as the executor" in text

    def test_hint_present_on_ingest_document_foreign_tag(self, store_factory: Any) -> None:
        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            text = _run(
                _call_tool_text(
                    "vesma_ingest_document",
                    {
                        "source_path": "/tmp/lax-nonexistent.md",
                        "doc_id": "d-1",
                        "tags": ["project:lax-wave", "agent:other-agent", "vesma:learning"],
                    },
                )
            )
        assert "Namespace violation" in text
        assert "Hint: to record yourself as the executor" in text

    def test_hint_absent_on_compress_foreign_agent(self, store_factory: Any) -> None:
        """vesma_compress has NO specialist parameter — the hint must not
        send the caller into a schema that cannot accept it."""
        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            text = _run(
                _call_tool_text(
                    "vesma_compress",
                    {"text": "compressible body", "agent": "other-agent"},
                )
            )
        assert "Namespace violation" in text
        assert "Hint: to record yourself as the executor" not in text

    def test_hint_absent_on_tags_bulk_add_foreign_tag(self, store_factory: Any) -> None:
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        mgr.add(
            MemoryCreate(
                content="seed for bulk add",
                tags=["project:lax-wave", "agent:harness-a", "vesma:learning"],
                source=MemorySource.MCP,
            ),
            project="lax-wave",
            agent="harness-a",
        )
        with mcp_identity("harness-a"):
            text = _run(
                _call_tool_text(
                    "vesma_tags",
                    {
                        "action": "add",
                        "tags": ["agent:other-agent"],
                        "dry_run": True,
                        "project": "lax-wave",
                    },
                )
            )
        assert "Namespace violation" in text
        assert "Hint: to record yourself as the executor" not in text


# ---------------------------------------------------------------------------
# Strict pins — lax removes NO strict case
# ---------------------------------------------------------------------------


class TestStrictUnchanged:
    def test_compress_foreign_agent_refused(self, store_factory: Any) -> None:
        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            text = _run(_call_tool_text("vesma_compress", {"text": "body", "agent": "other-agent"}))
        assert "Namespace violation" in text

    def test_context_rewrite_foreign_agent_refused(self, store_factory: Any) -> None:
        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            text = _run(
                _call_tool_text(
                    "vesma_context_rewrite",
                    {"content": "rewrite body", "project": "lax-wave", "agent": "other-agent"},
                )
            )
        assert "Namespace violation" in text

    def test_hooks_foreign_agent_refused(self, store_factory: Any) -> None:
        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            text = _run(
                _call_tool_text(
                    "vesma_hooks",
                    {
                        "action": "post_tool_call",
                        "session": "s-1",
                        "project": "lax-wave",
                        "agent": "other-agent",
                        "tool_name": "some_tool",
                        "output_text": "tool output",
                        "auto_compress": False,
                    },
                )
            )
        assert "Namespace violation" in text

    def test_import_foreign_row_refused_without_hint(self, store_factory: Any) -> None:
        """The import path refuses a foreign-authored row (mint gate on the
        pre-scan) with the DOWNGRADED base-class violation — a bulk RESTORE
        has no per-row specialist fix, so no hint rides the render."""
        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        export = {
            "format_version": "1.0",
            "mnemos_version": "test",
            "memories": [
                {
                    "id": "row-1",
                    "content": "foreign-authored row",
                    "tags": ["project:lax-wave", "agent:foreign-writer", "vesma:learning"],
                    "source": "cli",
                    "status": "published",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "foreign-export.json"
            source.write_text(json.dumps(export), encoding="utf-8")
            with mcp_identity("harness-a"):
                text = _run(
                    _call_tool_text(
                        "vesma_import",
                        {"source_path": str(source), "mode": "merge"},
                    )
                )
        assert "Namespace violation" in text
        assert "vesma_import: row 0" in text
        assert "Hint: to record yourself as the executor" not in text

    def test_lax_helper_is_identity_only(self) -> None:
        """Unit pin of the helper's contract: (a) identity=None passes the
        argument through with no declared rider; (b) a matching value is
        not a substitution; (c) a mismatch substitutes."""
        from vesma.mcp_namespace import lax_identity_agent_arg

        assert lax_identity_agent_arg("whoever", None) == ("whoever", None)
        assert lax_identity_agent_arg(None, McpIdentity(agent_id="a", jti="j")) == (None, None)
        assert lax_identity_agent_arg("a", McpIdentity(agent_id="a", jti="j")) == ("a", None)
        assert lax_identity_agent_arg("role-x", McpIdentity(agent_id="a", jti="j")) == (
            "a",
            "role-x",
        )


# ---------------------------------------------------------------------------
# Strip class — the new stamp is server-minted
# ---------------------------------------------------------------------------


class TestDeclaredStampStripClass:
    @pytest.fixture
    def mgr(self, store_factory: Any) -> MemoryManager:
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("harness-a"):
            mgr.save_checkpoint(
                {"goals": "strip-class seed"},
                project="lax-wave",
                agent="harness-a",
                declared_agent="tech-lead",
            )
        return mgr

    def test_generic_add_strips_client_forged_declared_stamp(self, mgr: MemoryManager) -> None:
        mem = mgr.add(
            MemoryCreate(
                content="forged declared stamp body",
                tags=["project:lax-wave", "agent:harness-a", "vesma:learning"],
                source=MemorySource.MCP,
                metadata={"checkpoint_agent_declared": "mallory"},
            ),
            project="lax-wave",
            agent="harness-a",
        )
        assert "checkpoint_agent_declared" not in mem.metadata

    def test_update_cannot_forge_or_rewrite_declared_stamp(self, mgr: MemoryManager) -> None:
        from vesma.models import MemoryUpdate

        mem = mgr.recall_context(project="lax-wave", limit=5)[0]
        updated = mgr.update(
            mem.id,
            MemoryUpdate(metadata={"checkpoint_agent_declared": "mallory", "other": 2}),
        )
        assert updated is not None
        assert updated.metadata["checkpoint_agent_declared"] == "tech-lead"
        assert updated.metadata["other"] == 2


# ---------------------------------------------------------------------------
# CCR marker spelling (card bf04e174 п.3)
# ---------------------------------------------------------------------------


class TestCcrMarkerSpelling:
    def test_build_marker_embeds_current_tool_name(self) -> None:
        from vesma.ccr import CCR_MARKER_TOOL, build_marker

        marker = build_marker("a" * 64, 100, 10)
        assert marker.endswith(f"retrieve via {CCR_MARKER_TOOL}]")
        assert "vesma_retrieve" in marker
        assert "mnemos_retrieve" not in marker

    def test_legacy_marker_still_parses(self) -> None:
        """No stranding: markers persisted by 5.x rows keep redeeming."""
        from vesma.ccr import parse_marker

        legacy = f"[compressed: {'b' * 64} | 100→10 chars | retrieve via mnemos_retrieve]"
        parsed = parse_marker(legacy)
        assert parsed is not None
        assert parsed["hash"] == "b" * 64
        assert parsed["span"] == (0, len(legacy))

    def test_new_marker_roundtrip(self) -> None:
        from vesma.ccr import build_marker, parse_marker

        marker = build_marker("c" * 64, 5000, 500)
        parsed = parse_marker(marker)
        assert parsed is not None
        assert parsed["hash"] == "c" * 64
        assert parsed["original_chars"] == 5000
        assert parsed["compressed_chars"] == 500


# ---------------------------------------------------------------------------
# Pack text pins (card bf04e174) — the corrected doctrine stays put
# ---------------------------------------------------------------------------


class TestPackTextsW2:
    def test_no_dead_tool_name_in_pack(self) -> None:
        """``mnemos_retrieve`` (a tool removed in 6.0) never re-appears in
        the pack; the legacy-marker mentions live in src/vesma/ccr.py
        only."""
        import re

        pack = Path(__file__).resolve().parent.parent / "integrations"
        offenders: list[str] = []
        for path in sorted(pack.rglob("*.md")):
            if re.search(r"mnemos_retrieve", path.read_text(encoding="utf-8")):
                offenders.append(path.name)
        assert not offenders

    def test_tag_contract_carries_board_shelf_rule(self) -> None:
        """The W3 world: the pack teaches board:queue as the shelf and
        task:<slug> as the scope; the old task:queue shelf spelling is
        gone from the pack texts."""
        root = Path(__file__).resolve().parent.parent / "integrations"
        contract = (root / "skills" / "vesma-tag-contract.md").read_text(encoding="utf-8")
        assert "`board:queue`" in contract
        assert "`task:<slug>`" in contract
        offenders: list[str] = []
        for path in sorted(root.rglob("*.md")):
            text = path.read_text(encoding="utf-8")
            # The ONLY allowed mentions: the explicit historical rename
            # note ("renamed from `task:queue`") and the prohibition
            # ("...`task:queue` as a shelf marker") — a USED occurrence of
            # the dead shelf spelling must stay out of the pack.
            normalized = text.replace("renamed from `task:queue`", "").replace(
                "`task:queue` as a shelf marker", ""
            )
            if "task:queue" in normalized:
                offenders.append(path.name)
        assert not offenders, offenders

    def test_always_on_block_no_legacy_inversion(self) -> None:
        """The audit's D-4 inversion ('server builds before 6.0 still
        accept the legacy vesma_* names') must never return: pre-6.0
        legacy names were mnemos_*, removed in 6.0."""
        block = (
            Path(__file__).resolve().parent.parent
            / "integrations"
            / "agents_md"
            / "vesma-always-on.md"
        ).read_text(encoding="utf-8")
        assert "still accept the legacy" not in block
        assert "legacy `mnemos_*` spellings" in block


# ---------------------------------------------------------------------------
# JSON sanity for the doc examples added by this wave
# ---------------------------------------------------------------------------


class TestW2ResultShape:
    def test_substitution_evidence_is_json_round_trippable(self) -> None:
        evidence = {"declared": "tech-lead", "used": "harness-a"}
        assert json.loads(json.dumps(evidence)) == evidence
