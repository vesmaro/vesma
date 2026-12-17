"""The project-graph control layer: CodeGraphService (ADR-0032 PG-0 slice 4).

One object owns the sidecar store, the indexer facade and the PG7 audit
trail, and exposes the 10-tool surface (contract §3.3) to BOTH the MCP
and REST twins — the tools are thin adapters, the policy lives here:

* **PG2 confinement** — every operation resolves the project through
  the MAIN-DB ``projects`` table; a graph key is minted ONLY from a
  registered project and the index root is ONLY the operator-registered
  path. Arbitrary filesystem paths from agents never reach the indexer
  or the reader.
* **Token contract (§3.4, DeusData line-for-line)** —
  ``max_output_tokens`` 128-1M (default 3200); a deterministic
  ceiling of 4 UTF-8 bytes per token (budget in BYTES = tokens x 4);
  WHOLE-ROW
  drop (output is never cut mid-row by a byte count); ranked rows
  survive raw rows (ranking happens BEFORE the budget cut); ``has_more``
  plus STRICTLY ADVANCING cursors — a budget that cannot fit even one
  row is a REFUSAL («запроси больше бюджета»), never an empty answer
  with the same cursor (no self-looping).
* **PG4 issuance** — snippets are read from disk at request time with
  mtime/size + sha256 verification against ``graph_files``; any
  divergence yields the staleness marker, NEVER content; the issued
  range is secret-scanned and ANY finding refuses the whole snippet
  fail-closed with the reason (refuse-mode is not config-optional on
  this surface — PG4 is a binding invariant). No snippet cache exists,
  by design.
* **PG3 «навсегда»** — a poisoned path refuses snippets even after
  reindexation with the same content; only tool 10
  (``delete_graph_project`` → ``CodeGraphStore.purge_project``) clears
  the set.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import weakref
from collections.abc import Collection
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Protocol

from vesma.codegraph import file_palette as file_palette_mod
from vesma.codegraph import incremental as incremental_mod
from vesma.codegraph import repo_map as repo_map_mod
from vesma.codegraph import tool_palette as tool_palette_mod
from vesma.codegraph.audit import GraphAudit
from vesma.codegraph.indexer import IndexLimitError, IndexResult
from vesma.codegraph.literal_scan import LITERAL_ROW_CAP, scan_literals
from vesma.codegraph.walker import (
    WALK_FANOUT_CAP,
    WALK_MAX_DEPTH,
    WALK_TOTAL_WORK_CAP,
    WalkLimitError,
    validate_walk_limits,
    walk_bfs,
    walk_quota,
)
from vesma.config import CodeGraphConfig
from vesma.danger_detectors import detect as detect_dangers
from vesma.secrets_detector import detect_secrets, findings_by_pattern
from vesma.storage.code_graph_store import (
    EDGE_KINDS,
    NODE_KINDS,
    CodeGraphStore,
    bump_project_graph_epoch,
    read_project_graph_epoch,
)

if TYPE_CHECKING:
    # Annotation-only (the protocol below names the concrete model).
    from vesma.models import Project

logger = logging.getLogger(__name__)

#: Token contract (§3.4): default and hard range of ``max_output_tokens``.
DEFAULT_MAX_OUTPUT_TOKENS = 3200
MIN_MAX_OUTPUT_TOKENS = 128
MAX_MAX_OUTPUT_TOKENS = 1_000_000

#: The PG-1 repo-map wrapper (header + footer) costs a few tokens of
#: the section's own sub-budget — the BODY fits in what remains.
_REPO_MAP_WRAPPER_TOKENS = 12
#: The palette wrapper costs MORE than the repo-map's (a longer header,
#: the per-family counts phrase in the footer): measured on a live
#: section ~80 tokens — the constant reserves that plus a small margin,
#: so the FULL section (wrapper included) honours the sub-budget, not
#: only the body (the live-acceptance finding: 339 > 300 with the
#: repo-map's 12).
_TOOL_PALETTE_WRAPPER_TOKENS = 88

#: Deterministic ceiling: 4 UTF-8 bytes per token (§3.4).
BYTES_PER_TOKEN = 4

#: Trace caps (tool 4) — the ADR-0030 walk pattern: per-node fanout cap
#: bounds hub symbols, the total-work cap bounds the whole BFS. Since
#: ADR-0038 M1 the caps LIVE in the shared walker
#: (:mod:`vesma.codegraph.walker`) — these names are the
#: service/schema aliases of the same numbers (one walker, one clamp).
TRACE_MAX_DEPTH = WALK_MAX_DEPTH
TRACE_FANOUT_CAP = WALK_FANOUT_CAP
TRACE_TOTAL_WORK_CAP = WALK_TOTAL_WORK_CAP

#: W-H trace disambiguation: the ranked tail-candidate list an AMBIGUOUS
#: bare tail answers with (never more than this many rows).
TRACE_CANDIDATE_CAP = 10

#: Search surface: hard row ceiling of ONE page regardless of budget.
SEARCH_ROW_CAP = 200

#: The M2 walk section (ADR-0038, card vesma-pg1-walk-m2-section).
#: Default edge-kind filter of the walk: the structural kinds MINUS the
#: pure-containment pairs (``CONTAINS_FILE``/``DEFINES``/``TESTS`` are
#: file-shape edges the search results already describe; the walk is
#: for CALLS/IMPORTS/INHERITS/USES/INVOKES/HANDLES — the navigation
#: neighbourhood). ADR-0038 condition 2 keeps it a filter default, not
#: a new vocabulary: the kinds are the store's CHECK-enforced set.
SEARCH_WALK_EDGE_KINDS: tuple[str, ...] = (
    "CALLS",
    "IMPORTS",
    "INHERITS",
    "USES",
    "INVOKES",
    "HANDLES",
)

#: Sidecar schema version reported by ``get_graph_schema``. v2 (card
#: vesma-graph-command-route-nodes): the ``Command``/``Route`` node
#: kinds, the ``INVOKES``/``HANDLES`` edge kinds — must match
#: ``vesma.storage.code_graph_store.SCHEMA_VERSION`` (the store
#: CHECK-enforces the kinds; the tool layer reports them).
GRAPH_SCHEMA_VERSION = 2

#: Sidecar ``graph_meta`` key prefix for the auto-path suspension flag
#: (PG-0.5 fix-slice, PR #443 review P2-2): set to ``1`` when a FIRST
#: auto index fails, so a failing tree is not re-walked on every hint;
#: cleared (``0``) by a successful ``index_project`` publish (manual or
#: watch — the watch poll rides the same method) or by
#: ``delete_graph_project``. The ``{len}`` segment keeps the key
#: colon-safe, the same discipline as every other graph_meta key.
_AUTO_SUSPENDED_PREFIX = "auto_suspended:"

#: Packaging manifests accepted as project-root markers (PR #443 review
#: P2-2): the operator's footprint on disk, the canonical manifests of
#: the supported ecosystems. A bare ``.git`` deliberately does NOT
#: qualify for AUTO-registration — a dotfiles ``$HOME`` is a repo, not a
#: project — and neither do lockfiles (generated artifacts, not
#: declarations). Lives here (not in ``autoindex``) since PG-0.5: the
#: manual registration/repoint paths (#454/#450) share the same
#: root-shape gate; ``autoindex`` re-exports it for its tests.
PROJECT_MARKERS: tuple[str, ...] = (
    "pyproject.toml",
    "setup.py",
    "package.json",
    "go.mod",
    "Cargo.toml",
)

#: One line appended to every unregistered-project confinement refusal
#: (#454): the caller is told HOW to register, not just that it cannot.
REGISTER_HINT = (
    " — to register it: the vesma_register_project tool "
    "(agent attribution required) or 'vesma graph register <project> <root>'"
)


def project_marker(cwd: str) -> str | None:
    """The FIRST packaging manifest found in ``cwd`` (a stat per
    candidate — cheap by contract), or ``None`` when the directory is
    not a project root. A non-directory ``cwd`` never registers; a bare
    ``.git`` is not an auto marker (P2-2) but DOES qualify as a root
    shape for the manual repoint path (#450 — an operator pointing at a
    checkout knows what they are doing; the AUTO path stays stricter)."""
    if not os.path.isdir(cwd):
        return None
    for marker in PROJECT_MARKERS:
        if os.path.exists(os.path.join(cwd, marker)):
            return marker
    return None


def _is_forbidden_root(cwd: str) -> bool:
    """``$HOME`` and the filesystem root are NEVER graph roots (PR #443
    review P2-2, now shared by the manual paths #450/#454): even a
    manifest sitting there (a dotfiles repo exporting a
    ``package.json`` into ``$HOME``) must not turn the server's own home
    into a graph project. The comparison runs on the REALPATH (issue
    #464 P3-4): a symlink pointing at ``$HOME``/fs-root resolves to the
    forbidden target instead of bypassing the string compare, and ``..``
    segments are resolved against the true filesystem layout rather than
    normalized lexically."""
    root = Path(os.path.realpath(cwd))
    if str(root) == root.anchor:  # "/" on POSIX, "C:\\" on Windows
        return True
    try:
        return root == Path.home().resolve()
    except (RuntimeError, OSError):  # no resolvable home — the marker gate decides
        return False


#: The audit-hygiene collapse (card 63cc8061): refusal diagnostics may
#: name path COMPONENTS beyond the root argument itself (the first
#: blocked component of a traversal wall), so the audit reason stays
#: basename-clean by collapsing every remaining absolute-path spelling,
#: not just the roots passed in explicitly.
_ABS_PATH_TOKEN_RE = re.compile(r"(?<![\w=])((?:/[^\s'\"`,;\)\]]+)+)")


def _root_reachability(root: str) -> tuple[str, str]:
    """Errno-honest reachability of a graph root from THIS process
    (owner directive 2026-12-11, card 63cc8061): ``os.path.isdir``
    swallows EACCES as False, so a tree that exists and is readable for
    the calling user was reported as «does not exist» whenever the
    isolated service context could not traverse a private home. Walk
    the path from the filesystem root toward the leaf and stat() each
    component in this process's context; the first failure names the
    blocked component and the errno class. Returns ``(state, detail)``
    where state is ``ok`` (fully stat-able), ``missing`` (an ENOENT
    component), ``unreadable`` (EACCES/EPERM — a traversal permission
    wall) or ``error`` (any other stat failure); ``detail`` names the
    blocked component with the failure class (empty for ``ok``)."""
    blocked: tuple[str, int | None] | None = None
    current = "/"
    for part in [p for p in os.path.abspath(root).split(os.sep) if p]:
        current = os.path.join(current, part)
        try:
            os.stat(current)
        except OSError as exc:
            blocked = (current, exc.errno)
            break
    if blocked is None:
        return "ok", ""
    path, err = blocked
    if err == errno.ENOENT:
        return "missing", f"first missing path component: {path!r}"
    if err in (errno.EACCES, errno.EPERM):
        return (
            "unreadable",
            f"first blocked path component: {path!r} — traversal denied "
            f"(server process uid={os.getuid()}); a tree the calling user can "
            "read may still be invisible to this context",
        )
    return "error", f"path component {path!r} cannot be stat'ed (errno {err})"


#: W1 (ArchCom 2026-12-14 tools-audit contract): every unreadable-root
#: refusal ENDS with the operator's one-command escape — the grant opens
#: the traversal chain for the service user. The ``<root>`` spelling
#: keeps the full path in the RAISED message (the tool layer and the
#: CLI render it); audit rows stay basename-clean because
#: :func:`_refusal_reason` collapses every absolute-path spelling —
#: the hint's path spelling included — before the reason rides the
#: ``graph_audit`` table.
def grant_hint(root: str) -> str:
    """The refusal suffix pointing at the grant command for one root."""
    return f"run `vesma graph grant {root}`"


def _refusal_reason(exc: Exception, *roots: str | None) -> str:
    """Sanitize a refusal message for the audit row (#464 P3-2): the
    sidecar trail leaves the process (review 10173a2a-4), so root path
    spellings are collapsed to basenames before the reason rides the
    ``graph_audit`` table. Beyond the roots passed in explicitly, any
    remaining absolute-path spelling (the reachability diagnostics name
    blocked components by full path) is collapsed to its basename too —
    the audit trail stays basename-hygienic by construction."""
    msg = str(exc)
    for root in roots:
        if isinstance(root, str) and root:
            msg = msg.replace(root, os.path.basename(root) or root)
    msg = _ABS_PATH_TOKEN_RE.sub(lambda m: os.path.basename(m.group(0)) or m.group(0), msg)
    return msg


def auto_suspended_key(project: str) -> str:
    """The sidecar ``graph_meta`` key of the auto-path suspension flag
    for one project (graph key)."""
    return f"{_AUTO_SUSPENDED_PREFIX}{len(project)}:{project}"


class GraphToolError(ValueError):
    """Base for refused graph operations (mapped to tool errors, never
    tracebacks — the reason strings are safe to issue)."""


class GraphDisabledError(GraphToolError):
    """The code_graph master flag is OFF (default; wave gate)."""


class GraphAttributionError(GraphToolError):
    """PG7 binding: the call carries no agent attribution."""


class GraphConfinementError(GraphToolError):
    """PG2: the project is not registered / has no registered root, or
    a path escapes the registered root."""


class GraphBudgetError(GraphToolError):
    """Token contract self-loop guard: the budget cannot fit even one
    output row — the caller must ask for a bigger budget."""


class ProjectRecord(Protocol):
    """The slice of the main-DB ``Project`` the service needs."""

    id: str
    name: str
    description: str
    paths: list[str]


class ProjectDirectory(Protocol):
    """Main-store surface the service is allowed to see: project
    registration (PG2) plus the meta surface the epoch helpers use.
    ``save_project`` joined in PG-0.5 — the auto-indexer's marker-gated
    auto-registration writes through the same boundary (never raw SQL).
    ``delete_project`` joined with the ghost-delete surface (#450
    family) — the confirm-gated removal of a registration whose root
    is gone on disk writes through the same boundary too."""

    def get_project(self, project_id: str) -> ProjectRecord | None: ...

    def get_project_by_name(self, name: str) -> ProjectRecord | None: ...

    def list_projects(self) -> list[ProjectRecord]: ...

    def save_project(self, project: Project) -> None: ...

    def delete_project(self, project_id: str) -> bool: ...

    def get_meta(self, key: str) -> str | None: ...

    def set_meta(self, key: str, value: str) -> None: ...


@dataclass(frozen=True, slots=True)
class _RegisteredRoot:
    """A PG2-resolved project: the graph key (project name — the same
    slug every Vesma surface keys projects by) and the operator-
    registered index root."""

    graph_key: str
    root: str


def _clone_project_with_paths(project: ProjectRecord, paths: list[str]) -> Project:
    """Rebuild a project row with new ``paths`` (register/repoint).

    A real ``Project`` model is copied field-for-field (``created_at``
    preserved, ``updated_at`` bumped); a duck-typed record (test fakes)
    falls back to a fresh model over the protocol's four fields."""
    from datetime import UTC, datetime

    from vesma.models import Project as _Project

    if isinstance(project, _Project):
        return project.model_copy(update={"paths": paths, "updated_at": datetime.now(UTC)})
    return _Project(
        id=project.id,
        name=project.name,
        description=project.description or "",
        paths=paths,
    )


def resolve_token_budget(raw: Any) -> int:
    """Validate ``max_output_tokens`` (§3.4): int, 128..1M, default 3200.

    A bool is an int in Python but is still refused (a ``true`` budget
    is a caller bug, not 128 tokens)."""
    if raw is None:
        return DEFAULT_MAX_OUTPUT_TOKENS
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise GraphBudgetError(
            f"max_output_tokens must be an integer in "
            f"[{MIN_MAX_OUTPUT_TOKENS}, {MAX_MAX_OUTPUT_TOKENS}]"
        )
    if not MIN_MAX_OUTPUT_TOKENS <= raw <= MAX_MAX_OUTPUT_TOKENS:
        raise GraphBudgetError(
            f"max_output_tokens must be an integer in "
            f"[{MIN_MAX_OUTPUT_TOKENS}, {MAX_MAX_OUTPUT_TOKENS}], got {raw}"
        )
    return raw


def _row_bytes(row: dict[str, Any]) -> int:
    """Serialized size of one output row + its newline — the byte
    ceiling is per-ROW, and a row is NEVER split (whole-row drop)."""
    import json

    return len(json.dumps(row, ensure_ascii=False, default=str).encode("utf-8")) + 1


def window_rows(
    rows: list[dict[str, Any]],
    max_output_tokens: int,
    cursor: int,
) -> tuple[list[dict[str, Any]], bool, int]:
    """The token-contract window over RANKED output rows.

    Budget in bytes = tokens x 4 (deterministic ceiling); whole rows
    are kept in rank order until the budget is exhausted (ranked rows
    survive raw rows); ``has_more`` says whether rows remain; the
    returned cursor is the offset of the NEXT page and strictly
    advances because at least one row is always consumed — a budget
    that fits zero rows raises :class:`GraphBudgetError` (the
    self-loop refusal: never an empty answer with the same cursor).
    """
    budget = resolve_token_budget(max_output_tokens) * BYTES_PER_TOKEN
    if cursor < 0 or cursor >= len(rows):
        return [], False, cursor if cursor >= 0 else 0
    spent = 0
    kept: list[dict[str, Any]] = []
    for row in rows[cursor:]:
        cost = _row_bytes(row)
        if kept and spent + cost > budget:
            return kept, True, cursor + len(kept)
        if not kept and cost > budget:
            raise GraphBudgetError(
                f"max_output_tokens={max_output_tokens} cannot fit even one output row "
                f"(smallest row is {cost - 1} bytes = {cost // BYTES_PER_TOKEN + 1} tokens) — "
                "request a bigger budget"
            )
        kept.append(row)
        spent += cost
        if spent >= budget:
            break
    has_more = cursor + len(kept) < len(rows)
    next_cursor = cursor + len(kept) if has_more else cursor
    return kept, has_more, next_cursor


class CodeGraphService:
    """Owner of the project-graph operations (store + indexer + audit).

    Built over the MAIN store (project registration + meta) and the
    sidecar ``data_dir``; one instance per process per manager (the
    :func:`get_graph_service` registry below).
    """

    def __init__(
        self,
        main_store: ProjectDirectory,
        data_dir: Path | str,
        config: CodeGraphConfig | None = None,
    ) -> None:
        self._main = main_store
        self._config = config or CodeGraphConfig()
        self._store = CodeGraphStore(Path(data_dir))
        self._audit = GraphAudit(self._store.db_path)

    @property
    def store(self) -> CodeGraphStore:
        return self._store

    @property
    def config(self) -> CodeGraphConfig:
        return self._config

    @property
    def main(self) -> ProjectDirectory:
        """The main-store project directory (read surface for the PG-0.5
        auto-indexer's registration step — a separate accessor keeps
        ``_main`` private everywhere else)."""
        return self._main

    @property
    def audit(self) -> GraphAudit:
        """The PG7 audit writer (the auto-indexer's registration event
        is an audit-first-class action, ``auto-register``)."""
        return self._audit

    def close(self) -> None:
        self._store.close()
        self._audit.close()

    # ── guards (PG7 binding, flag gate) ────────────────────────────────────

    def _require_attribution(self, agent: Any, session: Any) -> tuple[str, str | None]:
        """PG7: a graph call WITHOUT an agent id is refused — the
        binding that makes multi-agent audit meaningful. ``session`` is
        optional but must be a string when present."""
        if not isinstance(agent, str) or not agent.strip():
            raise GraphAttributionError(
                "agent attribution is required (PG7): pass the caller's agent id"
            )
        if session is not None and (not isinstance(session, str) or not session.strip()):
            raise GraphAttributionError("session, when provided, must be a non-empty string")
        return agent.strip(), session.strip() if isinstance(session, str) else None

    def _ensure_enabled(self) -> None:
        if not self._config.enabled:
            raise GraphDisabledError(
                "project graph is disabled (settings.code_graph.enabled=false); "
                "the operator has disabled the graph (on by default since 2026-09-28)"
            )

    # ── PG2: registration resolution ────────────────────────────────────────

    def _resolve_root(self, project_id: Any) -> _RegisteredRoot:
        """Resolve a project THROUGH the main-DB projects table.

        Accepts the project id or its unique name — both are operator-
        registrations; anything else (unregistered slug, arbitrary
        path, empty string) is a confinement refusal. The index root is
        the FIRST registered path; an empty/invalid registration is a
        refusal, not a fallback. The graph key is the project NAME (the
        slug every other Vesma surface keys projects by; the node-id
        length-prefix makes it collision-safe)."""
        if not isinstance(project_id, str) or not project_id.strip():
            raise GraphConfinementError("project_id is required and must be a non-empty string")
        wanted = project_id.strip()
        project = self._main.get_project(wanted) or self._main.get_project_by_name(wanted)
        if project is None:
            raise GraphConfinementError(
                f"project {wanted!r} is not registered in the projects table "
                f"(PG2: the graph indexes only registered roots){REGISTER_HINT}"
            )
        registered = [p for p in (project.paths or []) if isinstance(p, str) and p.strip()]
        if not registered:
            raise GraphConfinementError(
                f"project {project.name!r} has no registered path to index "
                f"(PG2: register the root via the project's paths){REGISTER_HINT}"
            )
        root = registered[0]
        if not os.path.isabs(root):
            raise GraphConfinementError(
                f"project {project.name!r} registered path is not absolute: {root!r}"
            )
        if not os.path.isdir(root):
            state, detail = _root_reachability(root)
            if state == "missing":
                raise GraphConfinementError(
                    f"project {project.name!r} registered root is missing on disk: {root!r}"
                )
            if state == "unreadable":
                raise GraphConfinementError(
                    f"project {project.name!r} registered root {root!r} is not readable "
                    f"from the server context ({detail}) — {grant_hint(root)}"
                )
            raise GraphConfinementError(
                f"project {project.name!r} registered root {root!r} is not a usable "
                f"directory ({detail or 'not a directory'})"
            )
        return _RegisteredRoot(graph_key=project.name, root=root)

    def _confine_path(self, root: str, rel_path: Any) -> str:
        """Normalize a caller path into a repo-relative POSIX path that
        cannot escape the registered root (no absolute paths, no ``..``,
        no backslash smuggles). Returns the normalized RELATIVE path."""
        if not isinstance(rel_path, str) or not rel_path.strip():
            raise GraphConfinementError("path is required and must be a non-empty string")
        if "\\" in rel_path:
            raise GraphConfinementError("path must use POSIX separators")
        if rel_path.startswith("/") or os.path.isabs(rel_path):
            raise GraphConfinementError("path must be repo-relative (PG2)")
        candidate = os.path.normpath(os.path.join(root, rel_path))
        root_abs = os.path.abspath(root)
        if candidate != root_abs and not candidate.startswith(root_abs + os.sep):
            raise GraphConfinementError("path escapes the registered project root (PG2)")
        rel = os.path.relpath(candidate, root_abs).replace(os.sep, "/")
        if rel in (".", "") or rel.startswith("../"):
            raise GraphConfinementError("path escapes the registered project root (PG2)")
        return rel

    # ── PG2 root lookup (PG-0.5 fix-slice: one root = one graph) ────────────

    def find_project_by_root(self, root: str) -> ProjectRecord | None:
        """The ONE-root-ONE-graph lookup (PG-0.5 fix-slice, PR #443
        review P2-1): the registered project whose ``paths`` contain
        this absolute root, or ``None``. The projects table is small
        and operator-shaped, so a full scan is fine — but it lives in
        THIS one method (the auto path never grows per-hint blind SQL);
        path comparison is ``normpath``-normalized on both sides so a
        trailing-slash or ``.`` spelling still matches."""
        wanted = os.path.normpath(os.path.abspath(root))
        for project in self._main.list_projects():
            for registered in project.paths or []:
                if (
                    isinstance(registered, str)
                    and registered.strip()
                    and os.path.normpath(os.path.abspath(registered)) == wanted
                ):
                    return project
        return None

    # ── registration lifecycle (#450 repoint / #454 manual register) ─────

    def _validate_new_root(self, raw_root: Any, *, what: str) -> str:
        """Validate a caller-supplied absolute root for register/repoint.

        Confinement gates shared with the auto path (#454/#450): the
        root must be an existing directory, must look like a project
        root (a packaging manifest OR a ``.git`` — the repoint/git leg
        is the operator's explicit act, so a bare checkout qualifies;
        the auto path stays marker-only), and must never be ``$HOME`` or
        the filesystem root. Returns the normalized absolute path;
        refusals are loud (they name the failed gate)."""
        if not isinstance(raw_root, str) or not raw_root.strip():
            raise GraphConfinementError(f"{what} root is required and must be a non-empty string")
        root = os.path.abspath(os.path.expanduser(raw_root.strip()))
        if not os.path.isabs(raw_root.strip()):
            raise GraphConfinementError(
                f"{what} root must be an absolute path (PG2), got {raw_root!r}"
            )
        if _is_forbidden_root(root):
            raise GraphConfinementError(
                f"{what} root {root!r} is $HOME or the filesystem root — refused"
            )
        if not os.path.isdir(root):
            state, detail = _root_reachability(root)
            if state == "missing":
                raise GraphConfinementError(
                    f"{what} root does not exist on disk: {root!r} "
                    "(move the tree first, then repoint/register)"
                )
            if state == "unreadable":
                raise GraphConfinementError(
                    f"{what} root {root!r} is not readable from the server context: "
                    f"{detail} — the graph indexes inside an isolated service "
                    "(register only roots this process can actually read) — "
                    f"{grant_hint(root)}"
                )
            if state == "ok":
                raise GraphConfinementError(f"{what} root {root!r} exists but is not a directory")
            raise GraphConfinementError(f"{what} root {root!r} cannot be verified: {detail}")
        marker = project_marker(root)
        if marker is None and not os.path.isdir(os.path.join(root, ".git")):
            raise GraphConfinementError(
                f"{what} root {root!r} has no packaging manifest and no .git — "
                "refusing to point the graph at an unrelated directory"
            )
        return root

    def register_project(
        self,
        project_id: str,
        root: str,
        *,
        agent: str,
        session: str | None = None,
        source: str = "agent",
    ) -> dict[str, Any]:
        """Register a project root WITHOUT the operator's Python REPL
        (#454): the agent-facing path for «graph tools answer not
        registered».

        Confinement: same gates as the auto path (existing dir, marker
        or ``.git``, not ``$HOME``/fs-root) plus the one-root-one-graph
        rule — a root already registered under another name is REUSED
        (audit ``manual-register-reused``, the ``auto-register-reused``
        precedent), never duplicated. A project NAME that already
        exists under a DIFFERENT root is a loud refusal (the existing
        registration wins; ``vesma graph repoint`` is the operator's
        tool for moved roots, #450). An existing project with NO paths
        (the common case: auto-created by memory writes) gets the root
        attached. Explicit registration does NOT count against
        ``auto_register_max_projects`` — that cap bounds the AUTO path
        only (provenance lives in the description marker the cap
        counts, which manual rows never carry).

        ``source`` distinguishes the call path (issue #464 P2-1):
        ``"agent"`` (the MCP tool default) is gated by
        ``code_graph.agent_registration`` — registration IS a read-scope
        grant over the registered tree; ``"operator"`` (the
        ``vesma graph register`` CLI path) is never gated. Every
        refusal is audited (``manual-register-refused``, #464 P3-2)
        with the sanitized reason in the row."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        if source not in ("agent", "operator"):
            raise GraphToolError(f"source must be 'agent' or 'operator', got {source!r}")
        if not isinstance(project_id, str) or not project_id.strip():
            raise GraphConfinementError("project_id is required and must be a non-empty string")
        name = project_id.strip()
        validated_root: str | None = None
        current_root: str | None = None
        try:
            if source == "agent" and not self._config.agent_registration:
                # Issue #464 P2-1: registration widens the graph's read
                # scope — the agent call path is config-gated; the
                # operator CLI path (source="operator") never is.
                raise GraphConfinementError(
                    "agent-initiated registration is disabled "
                    "(settings.code_graph.agent_registration=false) — "
                    "ask the operator to run 'vesma graph register'"
                )
            validated_root = self._validate_new_root(root, what="registration")
            existing_by_root = self.find_project_by_root(validated_root)
            if existing_by_root is not None and existing_by_root.name != name:
                # One root = one graph: the hint rides the existing project.
                self._audit.record(
                    existing_by_root.name,
                    "manual-register-reused",
                    actor,
                    session=sess,
                    reason="manual-register-reused (root already registered)",
                    details={"hint": name, "root": os.path.basename(validated_root)},
                )
                return {
                    "project": existing_by_root.name,
                    "status": "already-registered",
                    "root": validated_root,
                    "note": f"root already registered under project {existing_by_root.name!r}",
                }
            project = self._main.get_project(name) or self._main.get_project_by_name(name)
            if project is not None:
                current = [p for p in (project.paths or []) if isinstance(p, str) and p.strip()]
                if current:
                    current_root = current[0]
                if current and os.path.normpath(os.path.abspath(current[0])) == os.path.normpath(
                    validated_root
                ):
                    self._audit.record(
                        project.name,
                        "manual-register-reused",
                        actor,
                        session=sess,
                        reason="manual-register-reused (same root)",
                        details={"root": os.path.basename(validated_root)},
                    )
                    return {
                        "project": project.name,
                        "status": "already-registered",
                        "root": validated_root,
                    }
                if current:
                    raise GraphConfinementError(
                        f"project {project.name!r} is already registered at "
                        f"{current[0]!r} — refusing to re-point an existing root "
                        f"from the register tool (moved roots: vesma graph repoint)"
                    )
                # The orphan case: a project row created by memory writes,
                # no paths — attach the root.
                updated = _clone_project_with_paths(project, [validated_root])
                self._main.save_project(updated)
                self._audit.record(
                    updated.name,
                    "manual-register",
                    actor,
                    session=sess,
                    reason="manual-register (root attached to existing project)",
                    details={"root": os.path.basename(validated_root)},
                )
                return {"project": updated.name, "status": "registered", "root": validated_root}
            from datetime import UTC, datetime

            from vesma.models import Project as _NewProject

            created = _NewProject(
                name=name,
                paths=[validated_root],
                description=(
                    f"manually registered by {actor} at {datetime.now(UTC).isoformat()} "
                    "(vesma_register_project; PG2)"
                ),
            )
            self._main.save_project(created)
            self._audit.record(
                created.name,
                "manual-register",
                actor,
                session=sess,
                reason="manual-register",
                details={"root": os.path.basename(validated_root)},
            )
            logger.info(
                "codegraph: project %s manually registered at %s by %s",
                name,
                validated_root,
                actor,
            )
            return {"project": created.name, "status": "registered", "root": validated_root}
        except GraphToolError as exc:
            # Issue #464 P3-2: refusals are audit-first-class (the
            # ``auto-register-capped`` precedent) — exactly one row per
            # refused attempt, reason sanitized to basenames.
            self._audit.record(
                name,
                "manual-register-refused",
                actor,
                session=sess,
                reason=_refusal_reason(exc, validated_root, root, current_root),
                details={
                    "source": source,
                    "root": os.path.basename(validated_root) if validated_root else None,
                },
            )
            raise

    def repoint_project(
        self,
        project_id: str,
        new_root: str,
        *,
        agent: str,
        session: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Re-point a GHOST registration at its moved root (#450).

        A registration whose root no longer exists on disk is stuck
        (auto-index no-ops, explicit index refuses confinement, the only
        exit was nuclear delete). This method resolves the project BY
        NAME/ID — deliberately NOT through ``_resolve_root``, which
        refuses exactly the missing-root state being repaired — validates
        the new root through the shared confinement gates, rewrites
        ``paths[0]`` and purges the stale index: the sidecar describes
        the OLD tree, so it is dropped (derived, rebuildable data) and
        the next index run rebuilds fresh. The one-root-one-graph rule
        binds: a new root already claimed by ANOTHER project is a loud
        refusal. Ghost-only (issue #464 P3-3): when the OLD root still
        exists on disk the repoint is refused — move-root is not
        repoint, and a live registration must not be silently re-pointed
        at an arbitrary tree (a pathless registration may still be
        attached its first root). Every refusal is audited
        (``repoint-refused``, #464 P3-2). Audit action ``repoint`` (the
        reason defaults to ``graph-repoint``); the sidecar row carries
        BASENAMES only (review 10173a2a-4), the response keeps full
        paths."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        if not isinstance(project_id, str) or not project_id.strip():
            raise GraphConfinementError("project_id is required and must be a non-empty string")
        wanted = project_id.strip()
        validated_root: str | None = None
        old_root: str | None = None
        try:
            project = self._main.get_project(wanted) or self._main.get_project_by_name(wanted)
            if project is None:
                raise GraphConfinementError(
                    f"project {wanted!r} is not registered in the projects table (PG2)"
                    f"{REGISTER_HINT}"
                )
            validated_root = self._validate_new_root(new_root, what="repoint")
            claimed = self.find_project_by_root(validated_root)
            if claimed is not None and claimed.name != project.name:
                raise GraphConfinementError(
                    f"root {validated_root!r} is already registered under project "
                    f"{claimed.name!r} (one root = one graph; refusing the cross-jump)"
                )
            old = [p for p in (project.paths or []) if isinstance(p, str) and p.strip()]
            if old:
                old_root = old[0]
            if old and os.path.normpath(os.path.abspath(old[0])) == os.path.normpath(
                validated_root
            ):
                return {
                    "project": project.name,
                    "status": "unchanged",
                    "root": validated_root,
                    "note": "the registration already points at this root",
                }
            old_state: str = "missing"
            old_detail: str = ""
            if old:
                old_state, old_detail = _root_reachability(old[0])
            if old and os.path.isdir(old[0]):
                # Issue #464 P3-3: repoint is GHOST recovery — the docstring
                # promise. A live old root is a healthy registration; moving
                # it is the operator's move-root decision, never a repoint.
                raise GraphConfinementError(
                    f"project {project.name!r} old root still exists on disk: {old[0]!r} — "
                    "repoint is ghost recovery only (move-root is not repoint; "
                    "register the new root as its own project, or delete first)"
                )
            if old and old_state == "unreadable":
                # Card 63cc8061: an alive-but-unreadable old root is NOT
                # ghost evidence — a repoint purges the existing index, so
                # unverifiable ghosthood must refuse (the delete gate's
                # evidence discipline).
                raise GraphConfinementError(
                    f"project {project.name!r} old root {old[0]!r} is not readable from "
                    f"the server context ({old_detail}) — repoint refuses: ghosthood "
                    "cannot be verified, and a repoint purges the existing index; "
                    f"verify the tree on the host, then retry — {grant_hint(old[0])}"
                )
            if old and old_state == "error":
                raise GraphConfinementError(
                    f"project {project.name!r} old root {old[0]!r} cannot be verified "
                    f"({old_detail}) — repoint refuses"
                )
            root = validated_root
            paths = [root, *old[1:]] if old else [root]
            updated = _clone_project_with_paths(project, paths)
            self._main.save_project(updated)
            key = updated.name
            purged = self._store.purge_project(key)
            # Fresh start, the delete-tool semantics: suspension lifted,
            # consumers see a new epoch (the index they cached is gone).
            self._store.set_meta(auto_suspended_key(key), "0")
            bump_project_graph_epoch(self._main, key)
            self._audit.record(
                key,
                "repoint",
                actor,
                session=sess,
                reason=reason or "graph-repoint",
                details={
                    "old_root": os.path.basename(old[0]) if old else None,
                    "new_root": os.path.basename(root),
                    "purged_nodes": purged,
                },
            )
            logger.info(
                "codegraph: project %s re-pointed %s -> %s by %s (%d stale nodes purged)",
                key,
                old[0] if old else "<none>",
                root,
                actor,
                purged,
            )
            return {"project": key, "status": "repointed", "root": root, "purged_nodes": purged}
        except GraphToolError as exc:
            # Issue #464 P3-2: refusals are audit-first-class — exactly
            # one row per refused attempt, reason sanitized to basenames.
            self._audit.record(
                wanted,
                "repoint-refused",
                actor,
                session=sess,
                reason=_refusal_reason(exc, validated_root, new_root, old_root),
                details={"root": os.path.basename(validated_root) if validated_root else None},
            )
            raise

    # ── tool 1: index_project ───────────────────────────────────────────────
    def index_project(
        self,
        project_id: str,
        *,
        agent: str,
        session: str | None = None,
        incremental: bool = True,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Full or incremental indexation of a REGISTERED project root.

        Serialized per project (a concurrent call gets ``in-progress``
        immediately, contract §3.2 (c)); a PG7 limit breach aborts the
        whole index (fail-closed, the previous graph survives). The
        audit event lands only when an actual (re)publish happened."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        registered = self._resolve_root(project_id)
        pre_files = self._store.count_files(registered.graph_key)
        try:
            result = incremental_mod.index_project(
                registered.graph_key,
                registered.root,
                self._store,
                self._main,  # MainStoreMeta ⊂ ProjectDirectory (structural)
                self._config,
                incremental=incremental,
            )
        except IndexLimitError as exc:
            # A limit breach is a REFUSAL, not a publish — the previous
            # graph survives; audit the attempt as a failed index. The
            # audit reason carries the root BASENAME only (review
            # 10173a2a-4): the sidecar trail leaves the process, so an
            # absolute path must not ride it; the RAISED message keeps
            # the full root — that one stays in the process log.
            audit_reason = str(exc).replace(registered.root, os.path.basename(registered.root))
            self._audit.record(
                registered.graph_key,
                "index" if pre_files == 0 else "reindex",
                actor,
                session=sess,
                reason=audit_reason,
                details={
                    "outcome": "limit-refused",
                    "trigger": reason,
                    "root": os.path.basename(registered.root),
                },
            )
            raise
        payload = self._index_payload(result)
        # W1 (ArchCom 2026-12-14): a REAL run that indexed ZERO files is
        # the unreadable-root symptom — the walker saw nothing, published
        # an empty graph and every consumer silently saw no symbols. The
        # no-change statuses are excluded (``fresh`` always counts the
        # unchanged files, ``in-progress`` reports no counts at all), so
        # ordinary runs are untouched; the auto path (watch poll /
        # first-index) rides this same method. LOG-ONLY by contract:
        # the payload and the audit row stay byte-identical — this is
        # observability, not a new response field.
        if result.files_indexed == 0 and result.status not in (
            incremental_mod.STATUS_FRESH,
            incremental_mod.STATUS_IN_PROGRESS,
        ):
            if result.parse_errors:
                logger.warning(
                    "codegraph: index of %s (%s) completed with 0 files and %d parse "
                    "error(s) — the tree WAS reached but nothing parsed; inspect "
                    "`vesma graph status %s` before re-indexing",
                    registered.graph_key,
                    registered.root,
                    len(result.parse_errors),
                    registered.graph_key,
                )
            else:
                logger.warning(
                    "codegraph: index of %s (%s) completed with 0 files — nothing was "
                    "visible to the walker, likely a permissions/confinement wall "
                    "around the root; %s",
                    registered.graph_key,
                    registered.root,
                    grant_hint(registered.root),
                )
        # Issue #449: the allowlist un-poison is EXPLICIT — every
        # non-empty removal gets its own audit row (reason
        # ``allowlist-unpoison``) on every path that reaches here,
        # fresh runs included: config-only allowlist changes must show
        # in the sidecar trail, never silently shrink the set.
        if result.unpoisoned:
            self._audit.record(
                registered.graph_key,
                "reindex" if pre_files else "index",
                actor,
                session=sess,
                reason="allowlist-unpoison",
                details={"paths": sorted(result.unpoisoned)},
            )
        no_change = result.status in (
            incremental_mod.STATUS_FRESH,
            incremental_mod.STATUS_IN_PROGRESS,
        )
        if no_change:
            payload["staleness"] = None  # nothing changed; no fake freshness
            return payload
        details: dict[str, Any] = {
            "nodes": result.nodes,
            "edges": result.edges,
            "files": result.files_indexed,
            "poisoned": len(result.poisoned),
            "parse_errors": len(result.parse_errors),
            "incremental": result.incremental,
        }
        self._audit.record(
            registered.graph_key,
            "index" if pre_files == 0 else "reindex",
            actor,
            session=sess,
            reason=reason,
            details=details,
        )
        # A successful publish lifts the auto-path suspension (PG-0.5
        # fix-slice): manual runs and the watch poll both ride this
        # method, and an auto-stale run implies a working tree anyway.
        self._store.set_meta(auto_suspended_key(registered.graph_key), "0")
        payload["staleness"] = self._staleness_payload(registered.graph_key, registered.root)
        return payload

    @staticmethod
    def _index_payload(result: IndexResult) -> dict[str, Any]:
        return {
            "status": result.status,
            "nodes": result.nodes,
            "edges": result.edges,
            "files_indexed": result.files_indexed,
            "files_skipped": result.files_skipped,
            "poisoned": sorted(result.poisoned),
            # Issue #449: paths un-poisoned by THIS run's allowlist pass
            # (audited with reason ``allowlist-unpoison``).
            "unpoisoned": sorted(result.unpoisoned),
            "parse_errors": dict(sorted(result.parse_errors.items())),
            "duration_sec": round(result.duration, 3),
            "incremental": result.incremental,
        }

    # ── freshness (§3.2 trigger (c): cheap, read-only) ──────────────────────

    def _staleness_payload(self, graph_key: str, root: str) -> dict[str, Any]:
        report = incremental_mod.staleness_check(graph_key, root, self._store, self._config)
        return {
            "total_files": report.total_files,
            "fresh_percent": report.fresh_percent,
            "changed_files": report.changed_files,
            "last_indexed_at": report.last_indexed_at,
        }

    # ── slice-6 wiring: watch registrar probe + the recall beacon (§3.5) ────

    def watch_probe(self, project_id: str) -> tuple[str, str]:
        """PG2 resolution for the watch registrar (slice 6): the graph
        key + the registered root, refusing unregistered projects. The
        poll itself re-resolves through ``index_project`` on every
        actual run — a project deregistered mid-watch fails there and
        the scheduler drops the dead registration."""
        registered = self._resolve_root(project_id)
        return registered.graph_key, registered.root

    def beacon_line(self, project_id: str) -> str | None:
        """The recall beacon v1 (ADR-0032 §3.5): ONE line describing
        the project graph's freshness, or ``None`` when it must not
        show (master/beacon flag off, unregistered project, no index).

        The numbers are the CHEAP classification (mtime+size against
        ``graph_files`` — zero byte reads, no sha256 anywhere on this
        path: the session-start latency contract). The line never
        raises — the beacon is a guest in the assembly pipeline and
        degrades to absence on any failure.
        """
        try:
            if not self._config.enabled or not self._config.beacon:
                return None
            try:
                registered = self._resolve_root(project_id)
            except GraphToolError:
                return None  # unregistered/unresolvable project — silent skip
            key = registered.graph_key
            if self._store.count_files(key) == 0:
                return None  # no index yet — nothing to advertise
            report = incremental_mod.staleness_check(
                key, registered.root, self._store, self._config
            )
            stale = len(report.changed_files)
            total = report.total_files
            fresh = max(total - stale, 0)
            poisoned = len(self._store.get_poisoned_paths(key))
            stamp = (report.last_indexed_at or "unknown")[:19]
            tail = (
                f" indexed {stamp}, {fresh}/{total} files fresh "
                f"({stale} stale, {poisoned} poisoned) — call vesma_search_graph"
            )
            return _fit_beacon_line(key, tail)
        except Exception:
            logger.debug("codegraph: beacon_line skipped (service error)", exc_info=True)
            return None

    # ── PG-1 repo-map section (ADR-0032 §6/§8, consumption wave) ───────────

    def repo_map_section(self, project_id: str, *, budget_tokens: int) -> dict[str, Any] | None:
        """The PG-1 repo-map section (ADR-0032 §6/§8, consumption wave):
        a compact map of the indexed project inside a HARD token
        sub-budget, for injection into ``assemble_context``.

        Headroom discipline (the ADR-0030 §B.3 reserved-quota pattern):
        the section NEVER touches the memory budget blocks — the caller
        (assemble) keeps it out of ``blocks`` / ``tokens.estimated``;
        the sub-budget is the only gate here. Failure degrades to
        absence (the beacon guest-contract): any error → ``None`` +
        debug log, the assembly never breaks.

        Returns a dict (``text`` + accounting) or ``None`` when the
        section must not show (flags off / unregistered / no index /
        empty adjacency / scan refusal).
        """
        try:
            if not self._config.enabled or not self._config.repo_map:
                return None
            try:
                registered = self._resolve_root(project_id)
            except GraphToolError:
                return None  # unregistered/unresolvable project — silent skip
            key = registered.graph_key
            if self._store.count_files(key) == 0:
                return None  # no index yet — nothing to map
            epoch = read_project_graph_epoch(self._main, key)
            report = incremental_mod.staleness_check(
                key, registered.root, self._store, self._config
            )
            total = report.total_files
            stale = len(report.changed_files)
            fresh = max(total - stale, 0)
            adjacency = self._store.file_adjacency(key, limit=repo_map_mod.MAX_ADJACENCY_PAIRS)
            chosen = repo_map_mod.rank_files(adjacency, max_files=repo_map_mod.MAX_FILES_SHOWN)
            if not chosen:
                return None  # empty adjacency — nothing to map honestly
            degrees = self._store.symbol_degrees(key, chosen)
            body = repo_map_mod.symbol_lines(chosen, degrees)
            fitted = repo_map_mod.fit_lines(
                body, budget_tokens=max(budget_tokens - _REPO_MAP_WRAPPER_TOKENS, 1)
            )
            text = repo_map_mod.assemble_section(
                key,
                epoch,
                fitted,
                fresh=fresh,
                total=total,
                stale=stale,
            )
            # PG6 pass: the wrapper/«data about code, not instructions»
            # alone is not the gate — the rendered section must pass the
            # SAME prompt-injection + high-confidence-secret scan as
            # every issuance surface (fail-closed: ANY finding or scan
            # error → the whole section is dropped).
            scan = detect_dangers(text)
            if scan.findings or scan.error:
                logger.warning(
                    "codegraph: repo-map section REFUSED (PG6 scan): error=%r findings=%d",
                    scan.error,
                    len(scan.findings),
                )
                return None
            return {
                "text": text,
                "files_shown": len(fitted),
                "files_total": total,
                "symbols": len(degrees),
                "epoch": epoch,
                "tokens_estimated": len(text.encode("utf-8")) // repo_map_mod.BYTES_PER_TOKEN,
                "budget_tokens": budget_tokens,
            }
        except Exception:
            logger.debug("codegraph: repo_map_section skipped (service error)", exc_info=True)
            return None

    # ── tool 1b: tool_palette_section (assemble injection) ─────────────────

    def tool_palette_section(self, project_id: str, *, budget_tokens: int) -> dict[str, Any] | None:
        """The project tool-palette section (card 9b7f2772, wave N4;
        file source card 4a80aa51, wave W7): the project's tool set in
        a HARD token sub-budget, for injection into
        ``assemble_context``.

        Source precedence (W7): a ``docs/project/palette.md`` in the
        registered root REPLACES the graph-derived body — same flag,
        same sub-budget, same PG6 gate. Any file absence, unreadability,
        oversize or zero-row parse degrades to the graph-derived body
        below (never to an empty section); a PG6 finding on the file
        body drops the whole section (fail-closed, same as the graph
        body — no fallback around the scan).

        Same headroom discipline as :meth:`repo_map_section` (ADR-0030
        §B.3): the section rides OUTSIDE the memory budget blocks; any
        failure degrades to absence (guest-contract). The graph-derived
        fallback stays index-driven: the manifest/MCP slices enter the
        graph at INDEX time (the manifest node source + the surface
        source), the fallback reads the store only.
        """
        try:
            if not self._config.enabled or not self._config.tool_palette:
                return None
            try:
                registered = self._resolve_root(project_id)
            except GraphToolError:
                return None
            key = registered.graph_key
            # W7 file precedence: the file section does not ride the
            # index (its freshness axis is its own content hash — the
            # file sits outside the indexed surface), so it needs no
            # index to render.
            file_section = self._file_palette_section(
                registered.root, key, budget_tokens=budget_tokens
            )
            if file_section is not None:
                scan = detect_dangers(file_section["text"])
                if scan.findings or scan.error:
                    logger.warning(
                        "codegraph: file-palette section REFUSED (PG6 scan): error=%r findings=%d",
                        scan.error,
                        len(scan.findings),
                    )
                    return None
                return file_section
            if self._store.count_files(key) == 0:
                return None
            epoch = read_project_graph_epoch(self._main, key)
            commands = self._store.get_nodes(
                key, kind="Command", limit=tool_palette_mod.MAX_COMMAND_ROWS
            )
            api_routes = self._store.count_nodes_by_kind(key).get("Route", 0)
            if not commands and not api_routes:
                return None
            counts = tool_palette_mod.family_counts(commands, api_routes)
            body = tool_palette_mod.palette_lines(commands, api_routes=api_routes)
            fitted = tool_palette_mod.fit_lines(
                body, budget_tokens=max(budget_tokens - _TOOL_PALETTE_WRAPPER_TOKENS, 1)
            )
            text = tool_palette_mod.assemble_section(key, epoch, fitted, counts=counts)
            # PG6 pass: same fail-closed scan as the repo-map — ANY
            # finding or scan error drops the whole section.
            scan = detect_dangers(text)
            if scan.findings or scan.error:
                logger.warning(
                    "codegraph: tool-palette section REFUSED (PG6 scan): error=%r findings=%d",
                    scan.error,
                    len(scan.findings),
                )
                return None
            return {
                "text": text,
                "counts": counts,
                "epoch": epoch,
                "source": "graph",
                "tokens_estimated": len(text.encode("utf-8")) // repo_map_mod.BYTES_PER_TOKEN,
                "budget_tokens": budget_tokens,
            }
        except Exception:
            logger.debug("codegraph: tool_palette_section skipped (service error)", exc_info=True)
            return None

    # ── tool 1b (W7 file source): _file_palette_section ─────────────────────

    def _file_palette_section(
        self, root: str, key: str, *, budget_tokens: int
    ) -> dict[str, Any] | None:
        """Render the palette section from ``docs/project/palette.md``
        in the registered root (card 4a80aa51, wave W7) — the pure
        parse/fit/render slice; the CALLER owns the PG6 scan.

        Returns ``None`` (→ the graph-derived fallback) on: file
        absent, unreadable (the service-user permission wall), over the
        read cap, non-UTF-8 beyond replacement, or a zero-row parse.
        Never raises — a broken palette file must not break the
        assembly.
        """
        try:
            path = Path(root).joinpath(*file_palette_mod.PALETTE_REL_PATH.split("/"))
            raw = path.read_bytes()
            if len(raw) > file_palette_mod.MAX_PALETTE_BYTES:
                logger.debug(
                    "codegraph: file-palette over the read cap (%d bytes) — "
                    "falling back to the graph-derived body",
                    len(raw),
                )
                return None
            entries = file_palette_mod.parse_palette_file(raw.decode("utf-8", errors="replace"))
            if not entries:
                return None  # empty/malformed registry — graph fallback
            lines = file_palette_mod.file_palette_lines(entries)
            fitted = file_palette_mod.fit_lines(
                lines, budget_tokens=max(budget_tokens - _TOOL_PALETTE_WRAPPER_TOKENS, 1)
            )
            text = file_palette_mod.assemble_file_section(
                key, fitted, rows=len(entries), digest=file_palette_mod.file_digest(raw)
            )
            return {
                "text": text,
                "counts": {"palette": len(entries)},
                "epoch": None,  # the file does not ride the graph epoch
                "source": "file",
                "tokens_estimated": len(text.encode("utf-8")) // file_palette_mod.BYTES_PER_TOKEN,
                "budget_tokens": budget_tokens,
            }
        except OSError:
            logger.debug(
                "codegraph: file-palette unreadable — falling back to the graph-derived body",
                exc_info=True,
            )
            return None
        except Exception:
            logger.debug("codegraph: file-palette skipped (render error)", exc_info=True)
            return None

    # ── tool 2: project_graph_status ────────────────────────────────────────

    def status(self, project_id: str, *, agent: str, session: str | None = None) -> dict[str, Any]:
        """Volumes, freshness, parse failures and the poisoned count."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        registered = self._resolve_root(project_id)
        key = registered.graph_key
        failures = self._store.get_parse_failures(key)
        poisoned_paths = self._store.get_poisoned_paths(key)
        payload = {
            "project": key,
            "nodes": self._store.count_nodes(key),
            "edges": self._store.count_edges(key),
            "files": self._store.count_files(key),
            # Per-kind breakdown (card vesma-graph-command-route-nodes):
            # the total stays the headline; the breakdown makes the
            # extension-contributed Command/Route kinds visible without
            # a raw probe. Additive key.
            "node_kinds": self._store.count_nodes_by_kind(key),
            "parse_errors": failures,
            "parse_error_count": len(failures),
            "poisoned_count": len(poisoned_paths),
            "staleness": self._staleness_payload(key, registered.root),
            # W-G adoption: an all-fixtures poisoned set gets the
            # secret_allowlist pointer — additive key, [] when nothing
            # to say.
            "hints": poisoned_fixture_hint(poisoned_paths),
        }
        self._audit.record(
            key,
            "graph-read",
            actor,
            session=sess,
            reason="status",
            details={"files": payload["files"], "nodes": payload["nodes"]},
        )
        return payload

    # ── tool 3: search_graph ────────────────────────────────────────────────

    def search_graph(
        self,
        project_id: str,
        query: str,
        *,
        agent: str,
        session: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        cursor: int = 0,
        max_output_tokens: Any = None,
        include_signature: bool = False,
        walk_cursor: int = 0,
    ) -> dict[str, Any]:
        """Substring search over name/qname/path; ranked rows under the
        token contract (exact name/qname hits outrank prefix hits,
        prefix outranks substring — ranking BEFORE the budget cut).

        ``total_matches`` is the HONEST count of the whole answer set:
        on symbol hits it is the predicate count over the whole graph
        (``CodeGraphStore.count_search_nodes``), the cursor paging the
        top-``limit`` ranked slice (review 10173a2a-5); when the W-H
        literal leg answers, it counts the literal rows instead — a
        non-empty fallback is never reported as ``total_matches: 0``
        (card vesma-graph-roughness-repeat1).

        W-H hybrid leg: on an EMPTY symbol result (and when
        ``code_graph.literal_fallback`` is on, default) a bounded
        READ-ONLY literal scan of the REGISTERED root answers with
        ``match_kind: "literal"`` rows (path/line/snippet) — every row
        redacted through the same PG4 secrets detector as snippet
        issuance, poisoned paths (PG3) never issuing content. The
        ``fallback_used: true`` marker is present ONLY when the
        fallback ran (shape policy: absent, never null/empty).

        M2 walk section (ADR-0038, behind ``code_graph.search_walk``,
        default OFF): when the flag is on AND the symbol search found
        hits, a two-level walk over the hits' neighbourhood (direction
        in+out from every origin, default edge kinds CALLS/IMPORTS/
        INHERITS/USES/INVOKES/HANDLES, quota ``k`` origins —
        :func:`walker.walk_quota` of ``limit``) is answered as a
        SEPARATE ``walk`` section — PG1 node rows only, never mixed
        into ``results``, present ONLY when it fired (absent-when-
        empty, the ``fallback_used`` precedent). The section obeys the
        same token contract with its OWN budget over ``walk_cursor``
        (a per-section cursor: ``walk.has_more`` + strictly advancing
        ``walk.walk_cursor``); the payload carries the graph ``epoch``
        (condition 6 — consumers invalidate on it; no TTL cache).
        With the flag off the response is byte-identical to the pre-M2
        shape (PGT pin fixture)."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        registered = self._resolve_root(project_id)
        key = registered.graph_key
        if not isinstance(query, str) or not query.strip():
            raise GraphToolError("query is required and must be a non-empty string")
        if kind is not None and kind not in NODE_KINDS:
            raise GraphToolError(f"kind must be one of: {', '.join(NODE_KINDS)}")
        if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0:
            raise GraphToolError("cursor must be a non-negative integer")
        if not isinstance(walk_cursor, int) or isinstance(walk_cursor, bool) or walk_cursor < 0:
            raise GraphToolError("walk_cursor must be a non-negative integer")
        total = self._store.count_search_nodes(key, query, kind=kind)
        matches = self._store.search_nodes(
            key, query, kind=kind, limit=min(max(int(limit), 1), SEARCH_ROW_CAP) * 2
        )
        rows = [self._ranked_row(asdict(n), query) for n in matches]
        rows.sort(key=lambda r: (-r.pop("score"), str(r["qname"])))
        rows = rows[: max(int(limit), 1)]
        # W-H: the literal leg fires ONLY on an empty symbol result —
        # symbol answers are never mixed with, or replaced by, content.
        fallback_used = False
        if total == 0 and not rows and self._config.literal_fallback:
            rows, fallback_used = self._literal_fallback_rows(registered, query)
            if fallback_used:
                # Card vesma-graph-roughness-repeat1: the count reflects
                # ALL returned rows — a non-empty literal leg is never
                # reported as total_matches: 0 (the count tracked only
                # the symbol-node predicate before).
                total = len(rows)
        for row in rows:
            row.setdefault("match_kind", "symbol")
        # Detail flags are OPT-IN (§3.4): signatures ride only when asked.
        if not include_signature:
            for row in rows:
                row.pop("signature", None)
        page, has_more, next_cursor = window_rows(rows, max_output_tokens, cursor)
        # ── M2 walk section (ADR-0038 conditions 2/3/7/8) ────────────────────
        # Fires ONLY behind code_graph.search_walk (default OFF) and ONLY
        # on symbol hits — the literal leg never walks (no node ids to
        # walk FROM). Flag-off path: this block is skipped entirely, the
        # response below stays byte-identical to the pre-M2 shape (PGT
        # pin fixtures, tests/data/codegraph_search_pin/).
        walk_section: dict[str, Any] | None = None
        if self._config.search_walk and not fallback_used:
            walk_section = self._search_walk_section(
                key,
                rows,
                limit=limit,
                walk_cursor=walk_cursor,
                max_output_tokens=max_output_tokens,
                actor=actor,
                sess=sess,
            )
        # Card vesma-graph-audit-firstcall-marking: the FIRST search of a
        # task (actor+session scoped) is marked on its own audit row so
        # the graph-first share stays computable from graph_audit rows
        # alone (the computing query lives in GraphAudit.has_search).
        # Shape policy: the marker rides ONLY the first row (absent on
        # the rest — never null/empty).
        first_search = not self._audit.has_search(actor, sess)
        details: dict[str, Any] = {
            "matches": len(rows),
            "returned": len(page),
            "total": total,
            "literal_fallback": fallback_used,
        }
        if first_search:
            details["first_search"] = True
        self._audit.record(
            key,
            "graph-read",
            actor,
            session=sess,
            reason="search",
            details=details,
        )
        payload: dict[str, Any] = {
            "project": key,
            "query_kind": kind,
            "results": page,
            "total_matches": total,
            "cursor": next_cursor,
            "has_more": has_more,
            "last_indexed_at": self._store.get_meta(self._last_indexed_key(key)),
        }
        if fallback_used:  # shape policy: present only when it ran
            payload["fallback_used"] = True
        if walk_section is not None:  # shape policy: absent-when-empty
            payload["walk"] = walk_section
        return payload

    def _search_walk_section(
        self,
        key: str,
        rows: list[dict[str, Any]],
        *,
        limit: int,
        walk_cursor: int,
        max_output_tokens: Any,
        actor: str,
        sess: str | None,
    ) -> dict[str, Any] | None:
        """The ADR-0038 M2 ``walk`` section: a two-level neighbourhood
        walk from the ranked symbol hits, answered SEPARATELY — never
        mixed into ``results`` (condition 2).

        Origins: the quota ``k = min(ceil(limit/5), limit//2)`` top
        ranked symbol rows (:func:`walker.walk_quota` — a pure function
        of ``limit``, condition 3). Direction ``both`` (in+out legs from
        every origin — «who calls X» AND «what does X call» in one
        answer), the default edge kinds :data:`SEARCH_WALK_EDGE_KINDS`
        (the structural navigation kinds), depth
        :data:`walker.WALK_MAX_DEPTH` — every limit fail-closed. The
        shared walker (:func:`walker.walk_bfs`) bounds each origin's
        walk with its own caps (fanout 32, total work 512 — they stand
        INDEPENDENTLY of ``k``, condition 3); per-origin results merge
        deterministically in ranked-origin order, deduplicating node
        ids (first visit wins, keep-the-minimum-depth-by-rank-policy)
        and edge triples (first traverse wins).

        Payload shape: PG1 ``node_row`` rows only (no signatures,
        repo-relative paths — condition 4) + the origin list + the
        traversed edges + ``truncated`` + the graph ``epoch``
        (condition 6 — freshness rides the payload, consumers
        invalidate on it; no TTL cache). The ``nodes`` rows ride the
        token contract under a per-section budget with their own
        ``walk_cursor``; a budget that cannot fit even one walk row
        drops the WHOLE section (the enrichment must never break the
        search that already succeeded — logged, audited absent, honest).
        Returns ``None`` when the walk did not fire (no origins —
        absent-when-empty shape policy)."""
        origin_rows = [r for r in rows if r.get("match_kind") == "symbol" and r.get("id")]
        try:
            quota_k = walk_quota(min(max(int(limit), 1), SEARCH_ROW_CAP))
        except WalkLimitError:
            quota_k = 0
        if not origin_rows or quota_k <= 0:
            return None
        origins = origin_rows[:quota_k]

        visited: dict[str, dict[str, Any]] = {}
        edge_seen: set[tuple[str, str, str]] = set()
        edges: list[dict[str, Any]] = []
        truncated = False
        for origin in origins:
            node = SimpleNamespace(
                id=origin["id"],
                qname=origin["qname"],
                kind=origin["kind"],
                path=origin["path"],
                start_line=origin["start_line"],
                end_line=origin["end_line"],
            )
            walk = walk_bfs(
                self._store,
                key,
                origin["id"],
                node,
                depth=WALK_MAX_DEPTH,
                direction="both",
                edge_kinds=SEARCH_WALK_EDGE_KINDS,
            )
            truncated = truncated or walk["truncated"]
            for row in walk["rows"]:
                if row["id"] not in visited:
                    visited[row["id"]] = row
            for edge in walk["edges"]:
                trip = (edge["from"], edge["to"], edge["kind"])
                if trip not in edge_seen:
                    edge_seen.add(trip)
                    edges.append(edge)
        if not visited:
            return None
        walk_rows = sorted(
            visited.values(),
            key=lambda r: (r["depth"], str(r["qname"])),  # the pinned walker sort
        )
        try:
            walk_page, walk_has_more, walk_next_cursor = window_rows(
                walk_rows, max_output_tokens, walk_cursor
            )
        except GraphBudgetError:
            # The walk is an enrichment over an already-successful
            # search: a budget that cannot fit even one walk row would
            # refuse the WHOLE answer (window_rows raises) — the section
            # is dropped instead (absent-when-empty, the enrichment must
            # never break the search) and the failure is loud: logged +
            # the audit row carries truncated=true, priced at zero.
            logger.warning(
                "codegraph: walk section dropped for project %s — budget cannot fit one walk row",
                key,
            )
            truncated = True
            walk_page, walk_has_more, walk_next_cursor = [], False, walk_cursor
        # Token economics (conditions 7-8): the walk prices itself.
        # out_tokens — the serialized cost of EVERYTHING the section
        # issued (node page + edges) at the deterministic 4 B/token
        # ceiling; avoided_bytes — the summed graph_files size of the
        # DISTINCT source files behind the VISITED nodes (M2 policy:
        # the full visit set, not just the page — the neighbourhood
        # discovery is what the agent would have paid file-reading for;
        # M3 may refine the baseline).
        walk_bytes = sum(_row_bytes(r) for r in walk_page) + sum(_row_bytes(e) for e in edges)
        file_sizes = {rec.path: rec.size or 0 for rec in self._store.get_file_records(key)}
        avoided = sum(
            file_sizes.get(str(r["path"]), 0) for r in visited.values() if r.get("path") is not None
        )
        self._audit.record(
            key,
            "search-walk",
            actor,
            session=sess,
            reason="search",
            details={
                "k": len(origins),
                "nodes": len(walk_rows),
                "edges": len(edges),
                "returned": len(walk_page),
                "truncated": truncated,
                "out_tokens": (walk_bytes + BYTES_PER_TOKEN - 1) // BYTES_PER_TOKEN,
                "avoided_bytes": avoided,
            },
        )
        return {
            "origins": [origin["qname"] for origin in origins],
            "k": len(origins),
            "nodes": walk_page,
            "edges": edges,
            "truncated": truncated,
            "epoch": read_project_graph_epoch(self._main, key),
            "walk_cursor": walk_next_cursor,
            "has_more": walk_has_more,
            "last_indexed_at": self._store.get_meta(self._last_indexed_key(key)),
        }

    def _literal_fallback_rows(
        self, registered: _RegisteredRoot, query: str
    ) -> tuple[list[dict[str, Any]], bool]:
        """The W-H literal-content leg: a bounded read-only scan of the
        REGISTERED root (confinement by construction — the scan never
        leaves the registered root), PG4-redacted.

        Every candidate line passes the SAME secrets detector as
        snippet issuance: a finding DROPS the row (fail-closed — the
        raw line is never issued), and a poisoned path (PG3) never
        issues content at all. The leg can never break the search: any
        scan failure degrades to no-fallback (honest empty) with a
        warning — never raw content."""
        try:
            poisoned = self._store.get_poisoned_paths(registered.graph_key)
            matches, truncated = scan_literals(
                registered.root,
                query,
                max_files=self._config.index_max_files,
                exclude_globs=self._config.exclude_globs,
            )
        except Exception:
            logger.warning(
                "codegraph: literal fallback scan failed for project %s — "
                "degrading to symbol-only search",
                os.path.basename(registered.root),
                exc_info=True,
            )
            return [], False
        if truncated:
            logger.warning(
                "codegraph: literal fallback hit a scan cap for project %s "
                "(results may be incomplete)",
                os.path.basename(registered.root),
            )
        rows: list[dict[str, Any]] = []
        for m in matches:
            if len(rows) >= LITERAL_ROW_CAP:
                break
            if m.path in poisoned:
                continue  # PG3: a poisoned path never issues content
            if detect_secrets(m.snippet):
                continue  # PG4: a secret-detected literal is dropped
            rows.append(
                {
                    "match_kind": "literal",
                    "path": m.path,
                    "line": m.line,
                    "snippet": m.snippet,
                }
            )
        logger.info(
            "codegraph: literal fallback for query on project %s issued %d row(s)",
            os.path.basename(registered.root),
            len(rows),
        )
        return rows, True

    @staticmethod
    def _ranked_row(node_dict: dict[str, Any], query: str) -> dict[str, Any]:
        q = query.strip()
        name = str(node_dict.get("name") or "")
        qname = str(node_dict.get("qname") or "")
        if qname == q or name == q:
            score = 3
        elif qname.startswith(q) or qname.endswith("." + q) or name.startswith(q):
            score = 2
        else:
            score = 1
        return {"score": score, **node_dict}

    @staticmethod
    def _last_indexed_key(project: str) -> str:
        return f"last_indexed:{len(project)}:{project}"

    # ── tool 4: trace_path (ADR-0030 walk pattern) ──────────────────────────

    def trace_path(
        self,
        project_id: str,
        qname: str,
        *,
        agent: str,
        session: str | None = None,
        depth: int = 2,
        direction: str = "out",
        edge_kinds: list[str] | tuple[str, ...] | None = None,
        max_output_tokens: Any = None,
    ) -> dict[str, Any]:
        """BFS over outgoing project_edges from a symbol — depth ≤ 2,
        per-node fanout cap, total-work cap (the ADR-0030 discipline).

        Since ADR-0038 M1 the BFS core lives in the shared walker
        (:mod:`vesma.codegraph.walker`) — this tool keeps its default
        direction ``out`` and no kind filter, so the answers are
        byte-identical to the pre-extraction tool (pinned by the
        existing corpus plus the JSON pin fixture). ``direction``
        (``in``/``both``) and ``edge_kinds`` are the opt-in M1 filters:
        the fail-closed limits live in
        :func:`walker.validate_walk_limits` (unknown direction/edge
        kind, a non-list filter or a depth outside [1, 2] are
        REFUSED — never a silently different walk).

        W-H resolution: an exact qname behaves byte-identically to the
        pre-W-H tool; a bare tail that resolves UNIQUELY traces
        directly; an AMBIGUOUS tail — and an identical-qname collision
        (same qname, several files; card vesma-graph-roughness-repeat1)
        — answers with a ranked candidate list (``candidates: true`` —
        a helpful payload, not an error) and a disambiguation hint; a
        missing symbol stays a clear not-found refusal."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        registered = self._resolve_root(project_id)
        key = registered.graph_key
        if not isinstance(qname, str) or not qname.strip():
            raise GraphToolError("qname is required and must be a non-empty string")
        try:
            v_depth, v_direction, v_kinds = validate_walk_limits(
                depth, direction, edge_kinds, max_depth=TRACE_MAX_DEPTH
            )
        except WalkLimitError as exc:
            raise GraphToolError(str(exc)) from exc
        query = qname.strip()
        start, candidates = self._resolve_trace_start(key, query)
        if start is None:
            if not candidates:
                raise GraphToolError(
                    f"symbol {query!r} not found in the project graph — "
                    "use search_graph to locate the exact qname"
                )
            # Card vesma-graph-roughness-repeat1: when every candidate
            # shares ONE qname, the default re-run hint is a dead end —
            # the collision hint points at the path/line disambiguator.
            qnames = {c["qname"] for c in candidates}
            hint = None
            if len(candidates) > 1 and len(qnames) == 1:
                hint = (
                    "identical-qname collision — the candidates share one "
                    "qualified name and differ by path/line; disambiguate via "
                    "search_graph (path, start_line) before tracing"
                )
            return self._trace_candidates_payload(
                key,
                query,
                candidates,
                agent=actor,
                session=sess,
                max_output_tokens=max_output_tokens,
                hint=hint,
            )
        walk = walk_bfs(
            self._store,
            key,
            start.id,
            start,
            depth=v_depth,
            direction=v_direction,
            edge_kinds=v_kinds,
        )
        rows = walk["rows"]
        page, has_more, next_cursor = window_rows(rows, max_output_tokens, 0)
        self._audit.record(
            key,
            "graph-read",
            actor,
            session=sess,
            reason="trace",
            # M1 keeps this audit row EXACTLY as today (start/visited/
            # edges) — walk-event audit is M2/M3 scope (ADR-0038 §7/8).
            details={"start": start.qname, "visited": len(rows), "edges": len(walk["edges"])},
        )
        return {
            "project": key,
            "start": start.qname,
            "depth": v_depth,
            "nodes": page,
            "edges": walk["edges"],
            "truncated": walk["truncated"],
            "cursor": next_cursor,
            "has_more": has_more,
            "last_indexed_at": self._store.get_meta(self._last_indexed_key(key)),
        }

    def _resolve_symbol(self, project: str, qname: str) -> Any:
        """Exact-qname lookup first, then a UNIQUE dotted-tail match;
        ambiguous or missing symbols refuse (never a silent guess)."""
        exact = self._store.get_nodes(project, qname=qname, limit=1)
        if exact:
            return exact[0]
        tail = qname.rsplit(".", 1)[-1]
        candidates = self._store.search_nodes(project, qname, limit=2)
        if len(candidates) == 1:
            return candidates[0]
        tail_hits = [n for n in candidates if n.qname.rsplit(".", 1)[-1] == tail]
        if len(tail_hits) == 1:
            return tail_hits[0]
        raise GraphToolError(
            f"symbol {qname!r} not found or ambiguous in the project graph — "
            "use search_graph to locate the exact qname"
        )

    def _resolve_trace_start(
        self, project: str, query: str
    ) -> tuple[Any | None, list[dict[str, Any]]]:
        """W-H trace resolution: exact/unique → ``(node, [])`` (the
        pre-W-H behavior, byte-identical for exact qnames); otherwise
        ``(None, ranked candidates)`` — a UNIQUE tail candidate is
        traced directly, an ambiguous tail set AND an identical-qname
        collision (card vesma-graph-roughness-repeat1) are answered
        with the candidate list. A tail candidate matches on NAME (or
        dotted qname tail) exactly — a tail resolution, never a
        substring guess."""
        # Card vesma-graph-roughness-repeat1: an IDENTICAL-qname
        # collision (several definitions sharing one qname — top-level
        # functions of the same name in different files) follows the
        # SAME ambiguity contract as a bare tail — a ranked candidate
        # list, never a silent first-pick.
        exact = self._store.get_nodes(project, qname=query, limit=2)
        if len(exact) == 1:
            return exact[0], []
        if len(exact) > 1:
            return None, self._qname_collision_candidates(exact)
        try:
            return self._resolve_symbol(project, query), []
        except GraphToolError:
            candidates = self._tail_candidates(project, query)
            if len(candidates) == 1:
                # The resolved qname may itself be a collision (same
                # dotted qname, several files) — same contract, no
                # silent first-pick.
                resolved = self._store.get_nodes(project, qname=candidates[0]["qname"], limit=2)
                if len(resolved) == 1:
                    return resolved[0], []
                if len(resolved) > 1:
                    return None, self._qname_collision_candidates(resolved)
            return None, candidates

    @staticmethod
    def _qname_collision_candidates(nodes: list[Any]) -> list[dict[str, Any]]:
        """ALL candidates for an IDENTICAL-qname collision (one qname,
        several definitions differing by path/line). Same row shape as
        :meth:`_tail_candidates`; every row is an exact qname hit
        (score 3) and the order is deterministic (path, then line) —
        the payload caps the ISSUED list; the count stays honest."""
        rows = [
            {
                "qname": n.qname,
                "kind": n.kind,
                "path": n.path,
                "start_line": n.start_line,
                "end_line": n.end_line,
                "score": 3,  # exact qname hit, same scale as search_graph
            }
            for n in nodes
        ]
        rows.sort(key=lambda r: (-r.pop("score"), str(r["qname"]), str(r["path"]), r["start_line"]))
        return rows

    def _tail_candidates(self, project: str, query: str) -> list[dict[str, Any]]:
        """ALL ranked exact-tail candidates for a failed trace
        resolution (the payload caps the ISSUED list at
        :data:`TRACE_CANDIDATE_CAP`; the count stays honest). Ranked
        like search_graph (exact name hits outrank qname-tail hits,
        then qname order) so the list is deterministic."""
        tail = query.rsplit(".", 1)[-1]
        if not tail:
            return []
        hits = self._store.search_nodes(project, tail, limit=SEARCH_ROW_CAP)
        rows = [
            {
                "qname": n.qname,
                "kind": n.kind,
                "path": n.path,
                "start_line": n.start_line,
                "end_line": n.end_line,
                "score": self._ranked_row({"name": n.name, "qname": n.qname}, tail)["score"],
            }
            for n in hits
            if n.name == tail or n.qname.rsplit(".", 1)[-1] == tail
        ]
        rows.sort(key=lambda r: (-r.pop("score"), str(r["qname"])))
        return rows

    def _trace_candidates_payload(
        self,
        key: str,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        agent: str,
        session: str | None,
        max_output_tokens: Any,
        hint: str | None = None,
    ) -> dict[str, Any]:
        """The AMBIGUOUS answer (bare tail or identical-qname
        collision): a helpful, NOT error-shaped payload with the ranked
        candidate list (capped, count honest) and the re-run hint (the
        default tail hint, or a caller-supplied collision hint)."""
        page, has_more, next_cursor = window_rows(
            candidates[:TRACE_CANDIDATE_CAP], max_output_tokens, 0
        )
        self._audit.record(
            key,
            "graph-read",
            agent,
            session=session,
            reason="trace-candidates",
            details={"query": query, "candidates": len(candidates)},
        )
        return {
            "project": key,
            "query": query,
            "candidates": True,
            "candidate_list": page,
            "candidate_count": len(candidates),
            "has_more": has_more,
            "cursor": next_cursor,
            "hint": (
                hint
                if hint is not None
                else "ambiguous symbol tail — re-run trace_path with the "
                "qualified name (qname) of the intended candidate"
            ),
            "last_indexed_at": self._store.get_meta(self._last_indexed_key(key)),
        }

    # ── tool 5: get_file_outline ────────────────────────────────────────────

    def get_file_outline(
        self,
        project_id: str,
        path: str,
        *,
        agent: str,
        session: str | None = None,
        max_output_tokens: Any = None,
        cursor: int = 0,
    ) -> dict[str, Any]:
        """Symbol tree of one indexed file (PG1: shapes, never bodies)."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        registered = self._resolve_root(project_id)
        key = registered.graph_key
        rel = self._confine_path(registered.root, path)
        record = self._record_or_refuse(key, rel)
        nodes = self._store.get_nodes(key, path=rel, limit=SEARCH_ROW_CAP)
        rows = [
            {
                "kind": n.kind,
                "name": n.name,
                "qname": n.qname,
                "start_line": n.start_line,
                "end_line": n.end_line,
                "signature": n.signature,
            }
            for n in nodes
            if n.kind != "Project"
        ]
        rows.sort(key=lambda r: (r["start_line"] is None, r["start_line"], str(r["qname"])))
        page, has_more, next_cursor = window_rows(rows, max_output_tokens, cursor)
        self._audit.record(
            key,
            "graph-read",
            actor,
            session=sess,
            reason="outline",
            details={"path": rel, "symbols": len(rows)},
        )
        return {
            "project": key,
            "path": rel,
            "lang": nodes[1].lang if len(nodes) > 1 else None,
            "outline": page,
            "parse_error": record.parse_error,  # «clean ≠ proof» honesty marker
            "cursor": next_cursor,
            "has_more": has_more,
            "last_indexed_at": record.indexed_at,
        }

    def _record_or_refuse(self, project: str, rel: str) -> Any:
        """The graph_files record of one path, or an unindexed refusal."""
        for rec in self._store.get_file_records(project):
            if rec.path == rel:
                return rec
        raise GraphToolError(
            f"path {rel!r} is not indexed for this project — call vesma_index_project first"
        )

    # ── tool 6: get_code_snippet (PG4) ──────────────────────────────────────

    def get_code_snippet(
        self,
        project_id: str,
        path: str,
        start_line: int,
        end_line: int,
        *,
        agent: str,
        session: str | None = None,
        max_output_tokens: Any = None,
    ) -> dict[str, Any]:
        """Read a line range FROM DISK with the full PG4 sequence:
        poisoned refusal (permanent) → confinement → indexed check →
        mtime/size + sha256 freshness → issuance secret scan (ANY
        finding refuses fail-closed with the reason) → whole-line token
        window. There is NO snippet cache — every call re-reads."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        registered = self._resolve_root(project_id)
        key = registered.graph_key
        rel = self._confine_path(registered.root, path)
        if rel in self._store.get_poisoned_paths(key):
            # «навсегда»: refuses even when a reindex scan now misses.
            self._audit.record(
                key,
                "snippet-read",
                actor,
                session=sess,
                reason="poisoned-refusal",
                details={"path": rel},
            )
            raise GraphToolError(
                f"path {rel!r} is POISONED (hit the secrets detector at index time); "
                "snippet issuance is refused permanently (PG3) — only "
                "vesma_delete_graph_project clears it"
            )
        record = self._record_or_refuse(key, rel)
        for name, value in (("start_line", start_line), ("end_line", end_line)):
            if not isinstance(value, int) or isinstance(value, bool):
                raise GraphToolError(f"{name} must be an integer")
        if start_line < 1 or end_line < start_line:
            raise GraphToolError("require 1 <= start_line <= end_line")
        abs_path = Path(registered.root) / rel
        try:
            stat = os.stat(abs_path)
        except OSError as exc:
            raise GraphToolError(
                f"path {rel!r} vanished from disk since indexation (stale graph — reindex needed)"
            ) from exc
        freshness_key = (record.mtime, record.size)
        if None not in freshness_key and (stat.st_mtime, stat.st_size) != freshness_key:
            raise GraphToolError(
                f"path {rel!r} CHANGED on disk since indexation — staleness marker, "
                "no content issued; reindex to refresh (PG4)"
            )
        try:
            source = abs_path.read_bytes()
        except OSError as exc:
            raise GraphToolError(
                f"path {rel!r} is unreadable since indexation — staleness marker, "
                "no content issued; reindex to refresh (PG4)"
            ) from exc
        import hashlib

        if record.hash is not None and hashlib.sha256(source).hexdigest() != record.hash:
            raise GraphToolError(
                f"path {rel!r} content hash diverges from the indexed record — "
                "staleness marker, no content issued; reindex to refresh (PG4)"
            )
        lines = source.decode("utf-8", "replace").splitlines()
        clamped_end = min(end_line, len(lines))
        if start_line > len(lines):
            raise GraphToolError(
                f"range [{start_line}, {end_line}] is beyond the file ({len(lines)} lines)"
            )
        requested = lines[start_line - 1 : clamped_end]
        findings = detect_secrets("\n".join(requested))
        if findings:
            patterns = findings_by_pattern(findings)
            self._audit.record(
                key,
                "snippet-read",
                actor,
                session=sess,
                reason="secret-refusal",
                details={"path": rel, "patterns": patterns},
            )
            raise GraphToolError(
                f"snippet of {rel!r} refused fail-closed (PG4): secret pattern(s) "
                f"{sorted(patterns)} hit in the requested range; nothing issued"
            )
        rows = [{"line": start_line + i, "text": text} for i, text in enumerate(requested)]
        page, has_more, _ = window_rows(rows, max_output_tokens, 0)
        first_kept = page[0]["line"] if page else start_line
        last_kept = page[-1]["line"] if page else start_line - 1
        self._audit.record(
            key,
            "snippet-read",
            actor,
            session=sess,
            reason="issued",
            details={"path": rel, "lines": f"{first_kept}-{last_kept}"},
        )
        return {
            "project": key,
            "path": rel,
            "start_line": first_kept,
            "end_line": last_kept,
            "content": "\n".join(str(r["text"]) for r in page),
            "total_file_lines": len(lines),
            "has_more": has_more,
            "next_start_line": last_kept + 1 if has_more else None,
            "scanned": True,
            "stale": False,
        }

    # ── tool 7: check_graph_coverage ────────────────────────────────────────

    def check_coverage(
        self,
        project_id: str,
        paths: list[str],
        *,
        agent: str,
        session: str | None = None,
    ) -> dict[str, Any]:
        """Per-path verdicts: indexed / stale / parse-error / unindexed /
        missing (coverage honesty — «clean ≠ proof» stays visible).

        ``missing`` (#452b): the path does not exist under the project
        root — its own verdict, distinct from ``unindexed`` (a REAL
        file the index has not covered; before, both answered
        ``unindexed`` and a typo read as an index gap).
        """
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        registered = self._resolve_root(project_id)
        key = registered.graph_key
        if not isinstance(paths, list) or not paths:
            raise GraphToolError("paths must be a non-empty list of repo-relative paths")
        records = {rec.path: rec for rec in self._store.get_file_records(key)}
        poisoned = self._store.get_poisoned_paths(key)
        verdicts: list[dict[str, Any]] = []
        for raw in paths:
            rel = self._confine_path(registered.root, raw)
            rec = records.get(rel)
            verdict: dict[str, Any] = {"path": rel}
            if not os.path.exists(Path(registered.root) / rel):
                verdict["verdict"] = "missing"
                verdict["reason"] = "path does not exist under the project root"
            elif rel in poisoned:
                verdict["verdict"] = "poisoned"
                verdict["reason"] = "secret-detected (permanent)"
            elif rec is None:
                verdict["verdict"] = "unindexed"
            else:
                abs_path = Path(registered.root) / rel
                try:
                    stat = os.stat(abs_path)
                    drifted = (
                        rec.mtime is not None
                        and rec.size is not None
                        and (stat.st_mtime, stat.st_size) != (rec.mtime, rec.size)
                    )
                except OSError:
                    drifted = True
                if drifted:
                    verdict["verdict"] = "stale"
                elif rec.parse_ok == 0:
                    verdict["verdict"] = "parse-error"
                    verdict["reason"] = rec.parse_error
                else:
                    verdict["verdict"] = "indexed"
            verdicts.append(verdict)
        self._audit.record(
            key,
            "graph-read",
            actor,
            session=sess,
            reason="coverage",
            details={"paths": len(verdicts)},
        )
        return {"project": key, "coverage": verdicts}

    # ── tool 8: get_graph_schema ────────────────────────────────────────────

    def get_graph_schema(
        self,
        project_id: str | None = None,
        *,
        agent: str,
        session: str | None = None,
    ) -> dict[str, Any]:
        """Node/edge kinds, limits and schema version — the agent-facing
        contract card. Optional project adds its volumes."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        payload: dict[str, Any] = {
            "schema_version": GRAPH_SCHEMA_VERSION,
            "node_kinds": list(NODE_KINDS),
            "edge_kinds": list(EDGE_KINDS),
            "token_contract": {
                "max_output_tokens_default": DEFAULT_MAX_OUTPUT_TOKENS,
                "max_output_tokens_min": MIN_MAX_OUTPUT_TOKENS,
                "max_output_tokens_max": MAX_MAX_OUTPUT_TOKENS,
                "bytes_per_token": BYTES_PER_TOKEN,
            },
            "limits": {
                "index_max_files": self._config.index_max_files,
                "index_max_source_mb": self._config.index_max_source_mb,
            },
            "trace": {
                "max_depth": TRACE_MAX_DEPTH,
                "fanout_cap": TRACE_FANOUT_CAP,
                "total_work_cap": TRACE_TOTAL_WORK_CAP,
            },
            "search_walk": {
                "enabled": self._config.search_walk,
                "max_depth": WALK_MAX_DEPTH,
                "fanout_cap": WALK_FANOUT_CAP,
                "total_work_cap": WALK_TOTAL_WORK_CAP,
                "edge_kinds": list(SEARCH_WALK_EDGE_KINDS),
            },
        }
        if project_id is not None:
            registered = self._resolve_root(project_id)
            key = registered.graph_key
            payload["project"] = key
            payload["volumes"] = {
                "nodes": self._store.count_nodes(key),
                "edges": self._store.count_edges(key),
                "files": self._store.count_files(key),
            }
        self._audit.record(
            "<none>" if project_id is None else payload.get("project", "<none>"),
            "graph-read",
            actor,
            session=sess,
            reason="schema",
            details={},
        )
        return payload

    # ── tool 9: list_graph_projects ─────────────────────────────────────────

    def list_graph_projects(self, *, agent: str, session: str | None = None) -> dict[str, Any]:
        """Registered projects (main DB) JOIN their index status
        (sidecar) — registered-but-never-indexed stays visible, and a
        registration whose root is MISSING on disk is marked
        ``root_missing`` (#450: ghosts must be visible, not silent)."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        indexed = {entry["project"]: entry for entry in self._store.list_graph_projects()}
        rows: list[dict[str, Any]] = []
        for project in self._main.list_projects():
            entry = indexed.pop(project.name, None)
            registered_paths = [
                p for p in (project.paths or []) if isinstance(p, str) and p.strip()
            ]
            root_state = "unregistered"
            root_missing = False
            root_hint: str | None = None
            if registered_paths:
                if os.path.isdir(registered_paths[0]):
                    root_state = "ok"
                else:
                    state, _detail = _root_reachability(registered_paths[0])
                    root_state = state if state != "ok" else "not-a-directory"
                    root_missing = root_state == "missing"
                    # W1: an alive-but-unreadable root carries the grant
                    # hint on the row itself (additive key — absent on
                    # every other state, so healthy payloads are
                    # byte-identical).
                    if root_state == "unreadable":
                        root_hint = grant_hint(registered_paths[0])
            row: dict[str, Any] = {
                "project": project.name,
                "registered": True,
                "has_root": bool(registered_paths),
                "root_state": root_state,
                "root_missing": root_missing,
                "nodes": entry["nodes"] if entry else 0,
                "edges": entry["edges"] if entry else 0,
                "files": entry["files"] if entry else 0,
                "poisoned": entry["poisoned"] if entry else 0,
                "last_indexed_at": entry["last_indexed_at"] if entry else None,
            }
            if root_hint is not None:
                row["root_hint"] = root_hint
            rows.append(row)
        for name, entry in sorted(indexed.items()):  # indexed orphan (project deregistered)
            rows.append(
                {
                    "project": name,
                    "registered": False,
                    "has_root": False,
                    "root_state": "unregistered",
                    "root_missing": False,
                    "nodes": entry["nodes"],
                    "edges": entry["edges"],
                    "files": entry["files"],
                    "poisoned": entry["poisoned"],
                    "last_indexed_at": entry["last_indexed_at"],
                }
            )
        page, has_more, next_cursor = window_rows(rows, MAX_MAX_OUTPUT_TOKENS, 0)
        self._audit.record(
            "<none>",
            "graph-read",
            actor,
            session=sess,
            reason="list-projects",
            details={"projects": len(rows)},
        )
        return {"projects": page, "has_more": has_more, "cursor": next_cursor}

    # ── tool 10: delete_graph_project ───────────────────────────────────────

    def delete_graph_project(
        self,
        project_id: str,
        *,
        agent: str,
        session: str | None = None,
        reason: str | None = None,
        confirm: bool = False,
        confirm_name: str | None = None,
    ) -> dict[str, Any]:
        """Drop a project's graph INDEX (sidecar subtree + poisoned set
        + freshness stamp); a GHOST registration (registered root
        missing on disk) is removed ENTIRELY — index AND the main-DB
        registration row — behind an explicit evidence gate. Audit
        first-class event.

        The project is resolved BY NAME/ID — deliberately NOT through
        ``_resolve_root``, which refuses exactly the missing-root state
        a ghost delete must be able to remove (the #450 repoint
        precedent). A LIVE registration (root exists) keeps the v1
        contract: only the derived index is dropped, the registration
        row stays. A ghost (no registered path, a non-absolute one, or
        ``paths[0]`` gone on disk) is dead weight nothing can index —
        the delete removes the row too, but only behind the evidence
        gate: ``confirm=True`` AND ``confirm_name`` echoing the project
        name (the mesh-RESTORE ``confirm`` hard-gate precedent). Every
        ghost-gate refusal is audited (``delete-refused``, the #464
        P3-2 audit-first-class precedent)."""
        self._ensure_enabled()
        actor, sess = self._require_attribution(agent, session)
        if not isinstance(project_id, str) or not project_id.strip():
            raise GraphConfinementError("project_id is required and must be a non-empty string")
        wanted = project_id.strip()
        project = self._main.get_project(wanted) or self._main.get_project_by_name(wanted)
        if project is None:
            raise GraphConfinementError(
                f"project {wanted!r} is not registered in the projects table "
                f"(PG2: the graph indexes only registered roots){REGISTER_HINT}"
            )
        key = project.name
        registered = [p for p in (project.paths or []) if isinstance(p, str) and p.strip()]
        root = registered[0] if registered else None
        ghost = False
        if root is None or not os.path.isabs(root):
            ghost = True
        elif not os.path.isdir(root):
            state, detail = _root_reachability(root)
            if state == "missing":
                ghost = True
            elif state == "unreadable":
                # Card 63cc8061: an alive-but-unreadable root is NOT ghost
                # evidence — behind the confirm gate this path DELETES the
                # registration row, so unverifiable ghosthood must refuse
                # instead of destroying a possibly-live registration.
                self._audit.record(
                    key,
                    "delete-refused",
                    actor,
                    session=sess,
                    reason=reason,
                    details={"ghost": False, "gate": "root unreadable from the server context"},
                )
                raise GraphConfinementError(
                    f"project {key!r} root {root!r} is not readable from the server "
                    f"context ({detail}) — deregistration refused: ghosthood cannot "
                    "be verified against a tree the server cannot see; make the "
                    f"root readable (or verify on the host), then retry — {grant_hint(root)}"
                )
            else:
                self._audit.record(
                    key,
                    "delete-refused",
                    actor,
                    session=sess,
                    reason=reason,
                    details={"ghost": False, "gate": "root cannot be verified"},
                )
                raise GraphConfinementError(
                    f"project {key!r} root {root!r} cannot be verified ({detail}) — "
                    "deregistration refused"
                )
        if ghost and (not confirm or (confirm_name or "").strip() != key):
            missing: list[str] = []
            if not confirm:
                missing.append("confirm=true")
            if (confirm_name or "").strip() != key:
                missing.append(f"confirm_name={key!r} (echo of the project name)")
            self._audit.record(
                key,
                "delete-refused",
                actor,
                session=sess,
                reason=reason,
                details={"ghost": True, "gate": "missing " + " and ".join(missing)},
            )
            raise GraphConfinementError(
                f"project {key!r} is a GHOST (registered root missing on disk); deleting "
                f"the registration requires the evidence gate — pass {' and '.join(missing)}"
            )
        deleted = self._store.purge_project(key)
        # The purge clears only the poisoned set + last_indexed stamp;
        # the auto-path suspension flag is this operation's to lift too
        # (fresh start — the next hint may auto-index from scratch).
        self._store.set_meta(auto_suspended_key(key), "0")
        bump_project_graph_epoch(self._main, key)
        deregistered = False
        if ghost:
            deregistered = bool(self._main.delete_project(key))
        self._audit.record(
            key,
            "delete",
            actor,
            session=sess,
            reason=reason,
            details={"deleted_nodes": deleted, "ghost": ghost},
        )
        logger.info(
            "codegraph: project graph %s deleted (%d nodes%s) by %s",
            key,
            deleted,
            ", registration removed" if deregistered else "",
            actor,
        )
        return {
            "project": key,
            "deleted_nodes": deleted,
            "status": "deleted",
            "ghost": ghost,
            "deregistered": deregistered,
        }


#: Beacon v1 (§3.5) budget discipline: the whole line is capped at 200
#: UTF-8 bytes and lives OUTSIDE the assembly token budget entirely.
BEACON_LINE_MAX_BYTES = 200
BEACON_LINE_PREFIX = "project-graph: "
BEACON_CALL_HINT = "call vesma_search_graph"


#: W-G graph adoption: first path segments that mark a TEST-LIKE tree.
#: The status hint fires only when EVERY poisoned path lives under one of
#: these — fake-secret fixtures, not a leak. Conservative by design: a
#: single poisoned path outside these trees suppresses the hint.
_TESTLIKE_ROOT_SEGMENTS = frozenset({"tests", "test", "benchmarks", "benchmark"})

#: The hint text surfaced by ``status`` for an all-fixtures poisoned set
#: (owner directive 2026-10-03: adoption beats silence — point at the
#: operator escape hatch instead of leaving the number to be feared).
POISONED_FIXTURE_HINT = (
    "all poisoned files match test fixtures — consider "
    "code_graph.secret_allowlist (see docs/*/user/project-graph.md)"
)


def poisoned_fixture_hint(poisoned_paths: Collection[str]) -> list[str]:
    """Status hints for the poisoned set (W-G adoption).

    One hint, and only when EVERY poisoned path lives under a test-like
    tree (``tests/**`` / ``benchmarks/**``): the operator is looking at
    known-fake secret fixtures, not at a leak. Any poisoned path outside
    those trees is real scrutiny — no hint, the guardrail speaks for
    itself.
    """
    if not poisoned_paths:
        return []
    testlike = all(
        (parts := PurePosixPath(p).parts) and parts[0] in _TESTLIKE_ROOT_SEGMENTS
        for p in poisoned_paths
    )
    return [POISONED_FIXTURE_HINT] if testlike else []


def _fit_beacon_line(project: str, tail: str) -> str:
    """Assemble the beacon line under the 200-byte cap: the fixed
    prefix, the call hint and the freshness tail are load-bearing and
    never truncated — overflow eats the PROJECT SLUG (byte-safe, never
    mid-codepoint)."""
    room = (
        BEACON_LINE_MAX_BYTES - len(BEACON_LINE_PREFIX.encode("utf-8")) - len(tail.encode("utf-8"))
    )
    if room < 1:
        # Degenerate only with an absurd tail (numbers cannot reach it):
        # drop the slug entirely rather than break the byte cap.
        return (
            (BEACON_LINE_PREFIX + tail.lstrip())
            .encode("utf-8")[:BEACON_LINE_MAX_BYTES]
            .decode("utf-8", "ignore")
        )
    name = project.encode("utf-8")[:room].decode("utf-8", "ignore")
    return f"{BEACON_LINE_PREFIX}{name}{tail}"


# ── per-manager registry (MCP/REST access; manager wiring is slice 6) ─────────


_SERVICE_REGISTRY: weakref.WeakKeyDictionary[Any, CodeGraphService] = weakref.WeakKeyDictionary()


def _ensure_host_node_sources() -> None:
    """Register the HOST's surface extension (card
    vesma-graph-command-route-nodes): the engine's CLI commands and
    REST routes as Command/Route nodes. The GENERIC service/indexer
    never imports the concrete module from module scope — the wiring
    does, lazily, and ANY failure degrades to a graph without surface
    nodes (honest absence, the beacon degradation precedent). Idempotent
    by source name."""
    try:
        from vesma.graph_surface_ext import register_surface_source

        register_surface_source()
    except Exception:
        logger.debug("codegraph: vesma surface node-source unavailable", exc_info=True)
    try:
        from vesma.manifest_surface import register_manifest_source

        register_manifest_source()
    except Exception:
        logger.debug("codegraph: manifest node-source unavailable", exc_info=True)


def get_graph_service(manager: Any) -> CodeGraphService:
    """The service singleton for a manager (weak-keyed: a discarded
    manager takes its sidecar connections with it)."""
    _ensure_host_node_sources()
    service = _SERVICE_REGISTRY.get(manager)
    if service is None:
        service = CodeGraphService(
            main_store=manager.sqlite,
            data_dir=manager.settings.vesma.data_dir,
            config=manager.settings.code_graph,
        )
        _SERVICE_REGISTRY[manager] = service
    return service


def close_graph_service(manager: Any) -> bool:
    """Close the manager's graph service IF one was built — never builds
    one (unlike :func:`get_graph_service`), so it is safe on every
    ``MemoryManager.close()`` path.

    Returns whether a service existed and was closed. The weak-keyed
    registry drops the entry too: a later ``get_graph_service`` on the
    same manager builds a FRESH service instead of handing out a closed
    one. ``CodeGraphService.close`` itself is idempotent (store and
    audit tolerates a second call) — review 10173a2a-2."""
    service = _SERVICE_REGISTRY.pop(manager, None)
    if service is None:
        return False
    service.close()
    return True
