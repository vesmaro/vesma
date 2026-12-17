"""W3 board rename (archcom 149def1f) — ``task:queue`` → ``board:queue``.

The rename CAPABILITY (not the migration — the operator runs that): the
``free_subtypes`` opt-in on ``MemoryManager.tags_rename`` lets a
free-namespace slug (``task:<slug>`` / ``board:<slug>`` shape) rename
verbatim instead of being classified as an invalid ``vesma:<subtype>``.
``queue`` is not a vesma subtype, so the default path counts
``task:queue`` invalid — the pin pair (default skips / free renames) is
the heart of this suite.

Covered here:

* **Manager units** (isolated store): only ``task:queue`` renames;
  ``task:<slug>`` scopes are never touched; dry-run writes nothing;
  the rename is idempotent; FTS5 finds the NEW tag and not the old;
  an off-alphabet "subtype" still counts invalid even with
  ``free_subtypes=True``.
* **MCP plane unchanged** (the W2/W3 boundary): the dispatch surface
  does NOT gain ``free_subtypes`` — on /mcp the rename keeps the strict
  subtype semantics; ``assert_rows_owned`` and the ``agent:`` namespace
  refusal are intact.
* **CLI** — the operator flag exists (the migration command rides it).
"""

from __future__ import annotations

import asyncio
import inspect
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
from vesma.models import VESMA_TAG_SUBTYPES, MemoryCreate, MemorySource, MemoryStatus

# ---------------------------------------------------------------------------
# Fixtures — isolated MemoryManager per test (the test_tags_rename.py shape)
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_settings() -> Iterator[Settings]:
    """Yield a Settings object backed by a temporary directory."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        settings = Settings(
            vesma={
                "vault_path": str(tmp / "vault"),
                "data_dir": str(tmp / "data"),
                "db_name": "test.db",
            },
            embedding={"provider": "onnx"},
        )
        settings.resolve_paths()
        yield settings


@pytest.fixture
def tmp_manager(tmp_settings: Settings) -> Iterator[MemoryManager]:
    """Yield a MemoryManager with isolated storage and a mock embedder."""
    mgr = MemoryManager(tmp_settings)
    mock_embedder = MagicMock()
    mock_embedder.embed.return_value = [0.1] * 384
    mgr._embedder = mock_embedder
    yield mgr
    mgr.close()


def _seed(mgr: MemoryManager, content: str, tags: list[str]) -> Any:
    """One memory row with controlled tags (strict-contract-valid)."""
    return mgr.add(
        MemoryCreate(
            content=content,
            tags=["project:w3-board", "agent:ops", "vesma:open-question", *tags],
            source=MemorySource.MCP,
            status=MemoryStatus.PUBLISHED,
        ),
        project="w3-board",
        agent="ops",
    )


@pytest.fixture
def board_store(tmp_manager: MemoryManager) -> dict[str, Any]:
    """Two queued entries + one task-scoped entry that must NOT move."""
    queued_1 = _seed(
        tmp_manager,
        "queued work item one",
        ["task:queue", "owner:tech-lead"],
    )
    queued_2 = _seed(
        tmp_manager,
        "queued work item two",
        ["task:queue"],
    )
    scoped = _seed(
        tmp_manager,
        "task-scoped learning, not a shelf entry",
        ["task:sdk2-hardening"],
    )
    return {"mgr": tmp_manager, "queued_1": queued_1, "queued_2": queued_2, "scoped": scoped}


# ---------------------------------------------------------------------------
# Manager units
# ---------------------------------------------------------------------------


class TestBoardRename:
    def test_queue_is_not_a_vesma_subtype(self) -> None:
        """Why free_subtypes exists: ``queue`` is a free-namespace slug,
        not a ``vesma:<subtype>`` category — the default rename path
        classifies task:queue as invalid."""
        assert "queue" not in VESMA_TAG_SUBTYPES

    def test_default_path_counts_task_queue_invalid(self, board_store: dict[str, Any]) -> None:
        """Legacy pin: without the opt-in NOTHING renames and task:queue
        lands in skipped_invalid (the archcom assumption 'it already
        works' verified FALSE — the capability needed the opt-in)."""
        mgr: MemoryManager = board_store["mgr"]
        report = mgr.tags_rename(
            from_prefix="task:",
            to_prefix="board:",
            subtypes=["queue"],
        )
        assert report["renamed"] == 0
        assert report["skipped_invalid"] >= 1
        assert board_store["queued_1"].tags.count("task:queue") == 1

    def test_free_subtypes_renames_only_queue(self, board_store: dict[str, Any]) -> None:
        """The W3 capability: with the opt-in ONLY task:queue renames; a
        task-scoped slug (task:sdk2-hardening) is never touched."""
        mgr: MemoryManager = board_store["mgr"]
        report = mgr.tags_rename(
            from_prefix="task:",
            to_prefix="board:",
            subtypes=["queue"],
            dry_run=False,
            free_subtypes=True,
        )
        assert report["renamed"] == 2
        assert report["skipped_invalid"] == 0
        fresh_queued = mgr.sqlite.get(str(board_store["queued_1"].id))
        fresh_scoped = mgr.sqlite.get(str(board_store["scoped"].id))
        assert fresh_queued is not None and "board:queue" in fresh_queued.tags
        assert fresh_queued.tags.count("task:queue") == 0
        assert fresh_scoped is not None and "task:sdk2-hardening" in fresh_scoped.tags
        assert not any(t.startswith("board:") for t in fresh_scoped.tags)

    def test_dry_run_writes_nothing(self, board_store: dict[str, Any]) -> None:
        """dry_run (default) reports the WOULD-rename count and leaves the
        store byte-identical; the apply then lands and a second run is
        idempotent (renamed=0)."""
        mgr: MemoryManager = board_store["mgr"]
        dry = mgr.tags_rename(
            from_prefix="task:",
            to_prefix="board:",
            subtypes=["queue"],
            dry_run=True,
            free_subtypes=True,
        )
        assert dry["renamed"] == 2
        assert dry["dry_run"] is True
        fresh = mgr.sqlite.get(str(board_store["queued_1"].id))
        assert fresh is not None and "task:queue" in fresh.tags

        applied = mgr.tags_rename(
            from_prefix="task:",
            to_prefix="board:",
            subtypes=["queue"],
            dry_run=False,
            free_subtypes=True,
        )
        assert applied["renamed"] == 2
        assert applied["dry_run"] is False

        again = mgr.tags_rename(
            from_prefix="task:",
            to_prefix="board:",
            subtypes=["queue"],
            dry_run=False,
            free_subtypes=True,
        )
        assert again["renamed"] == 0

    def test_fts5_finds_new_tag_not_old(self, board_store: dict[str, Any]) -> None:
        """The rename goes through update_fields, so the FTS5 external-
        content index follows (the #79 contract): after the apply, the
        NEW tag is searchable and the OLD one is gone."""
        mgr: MemoryManager = board_store["mgr"]
        mgr.tags_rename(
            from_prefix="task:",
            to_prefix="board:",
            subtypes=["queue"],
            dry_run=False,
            free_subtypes=True,
        )
        new_hits = mgr.search("queued work item", tags=["board:queue"], limit=10)
        assert {str(r.memory.id) for r in new_hits} >= {
            str(board_store["queued_1"].id),
            str(board_store["queued_2"].id),
        }
        old_hits = mgr.search("queued work item", tags=["task:queue"], limit=10)
        assert not old_hits

    def test_free_subtypes_still_rejects_non_slug(self, board_store: dict[str, Any]) -> None:
        """The opt-in is NOT a free pass: an off-alphabet value (spaces,
        uppercase, too long) still counts invalid even with
        free_subtypes=True — the slug shape gate stays."""
        mgr: MemoryManager = board_store["mgr"]
        _seed(mgr, "odd shelf entry", ["task:Not A Slug!"])
        report = mgr.tags_rename(
            from_prefix="task:",
            to_prefix="board:",
            subtypes=["Not A Slug!"],
            free_subtypes=True,
        )
        assert report["renamed"] == 0
        assert report["skipped_invalid"] == 1

    def test_whitelist_still_scopes_free_renames(self, board_store: dict[str, Any]) -> None:
        """No whitelist + free_subtypes renames every slug-shaped task:
        tag — including task scopes. That is why the operator command
        pins --subtypes queue; pinned here so the semantic difference is
        explicit."""
        mgr: MemoryManager = board_store["mgr"]
        report = mgr.tags_rename(
            from_prefix="task:",
            to_prefix="board:",
            dry_run=False,
            free_subtypes=True,
        )
        # every task:* tag renamed (queue AND sdk2-hardening)
        assert report["renamed"] == 3
        fresh_scoped = mgr.sqlite.get(str(board_store["scoped"].id))
        assert fresh_scoped is not None and "board:sdk2-hardening" in fresh_scoped.tags


# ---------------------------------------------------------------------------
# MCP plane unchanged (the W2/W3 boundary)
# ---------------------------------------------------------------------------


def _base_settings(tmp: Path) -> Settings:
    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        embedding={"provider": "onnx"},
        scanner={"enabled": False},
    )
    settings.resolve_paths()
    return settings


@pytest.fixture
def store_factory(monkeypatch: pytest.MonkeyPatch) -> Any:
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
def mcp_identity(agent: str, jti: str = "jti-w3") -> Iterator[McpIdentity]:
    """The gate's set/reset discipline (sync — the contextvar ops are sync)."""
    token = set_request_identity(McpIdentity(agent_id=agent, jti=jti))
    try:
        yield current_identity()
    finally:
        reset_request_identity(token)


async def _dispatch(name: str, arguments: dict[str, Any]) -> Any:
    from vesma import mcp_server

    return await mcp_server._dispatch(name, arguments)


def _run(coro: Any) -> Any:
    return asyncio.new_event_loop().run_until_complete(coro)


class TestMcpPlaneUnchanged:
    def test_mcp_rename_keeps_strict_subtype_semantics(self, store_factory: Any) -> None:
        """The dispatch surface does NOT expose free_subtypes: on /mcp the
        same task:queue rename still counts invalid — the migration is an
        OPERATOR act on the CLI plane, never a harness-side one."""
        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        _seed(mgr, "queued entry", ["task:queue"])
        with mcp_identity("ops"):
            body = _run(
                _dispatch(
                    "vesma_tags_rename",
                    {
                        "from_prefix": "task:",
                        "to_prefix": "board:",
                        "subtypes": ["queue"],
                        "dry_run": False,
                    },
                )
            )
        assert isinstance(body, dict)
        assert body["renamed"] == 0
        assert body["skipped_invalid"] >= 1
        row = mgr.search("queued entry", limit=5)[0]
        assert "task:queue" in row.memory.tags

    def test_mcp_rename_agent_namespace_still_refused(self, store_factory: Any) -> None:
        """enforce_bulk_rename_prefixes pin: FROM/TO agent: stays refused
        on /mcp — W3 did not touch the ownership-namespace guard."""
        from vesma.mcp_namespace import NamespaceViolationError

        store_factory(_base_settings(Path(tempfile.mkdtemp())))
        with mcp_identity("ops"), pytest.raises(NamespaceViolationError):
            _run(
                _dispatch(
                    "vesma_tags_rename",
                    {"from_prefix": "agent:", "to_prefix": "board:", "dry_run": True},
                )
            )

    def test_mcp_rename_row_ownership_still_gates(self, store_factory: Any) -> None:
        """assert_rows_owned pin: a bulk rename whose affected population
        includes a FOREIGN row is refused under identity. (The task:
        prefix variant exercises nothing here BY DESIGN — on the strict
        path task:queue counts invalid, mutates no row, so the gate has
        an empty affected set; the pin uses prefixes that really match.)"""
        from vesma.mcp_namespace import NamespaceViolationError

        mgr = store_factory(_base_settings(Path(tempfile.mkdtemp())))
        foreign = mgr.add(
            MemoryCreate(
                content="foreign tagged row",
                tags=["project:w3-board", "agent:other-agent", "vesma:open-question"],
                source=MemorySource.MCP,
                status=MemoryStatus.PUBLISHED,
            ),
            project="w3-board",
            agent="other-agent",
        )
        assert foreign is not None
        with mcp_identity("ops"), pytest.raises(NamespaceViolationError):
            _run(
                _dispatch(
                    "vesma_tags_rename",
                    {
                        "from_prefix": "vesma:",
                        "to_prefix": "board:",
                        "subtypes": ["open-question"],
                        "dry_run": False,
                    },
                )
            )


# ---------------------------------------------------------------------------
# CLI operator flag
# ---------------------------------------------------------------------------


class TestCliOperatorFlag:
    def test_tags_rename_cli_accepts_free_subtypes(self) -> None:
        """The operator migration command rides --free-subtypes; the typer
        command must expose the flag and forward it (W3 board rename)."""
        from vesma.cli.main import tags_rename

        params = inspect.signature(tags_rename).parameters
        assert "free_subtypes" in params
        assert "subtypes" in params
