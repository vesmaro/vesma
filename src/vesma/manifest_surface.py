"""Project manifests as project-graph Command nodes (card 9b7f2772).

The palette's manifest slice: Makefile targets, ``pyproject.toml``
``[project.scripts]`` entry points and the ``scripts/`` directory enter
the graph AT INDEX TIME through the ADR-0032 node-source seam — so the
tool-palette section renders from the INDEX ONLY. Assemble-time disk
reads are deliberately NOT used: a root unreadable by the service user
at assemble time would silently shrink the palette (the P0
graph-root-access permission wall), while an index-side read failure
degrades honestly to no contribution.

NO new parser dependency: a bounded top-level Makefile scan (the ``##``
help-comment convention — whatever the repo documents becomes the
node's one-line help), ``tomllib`` for pyproject, one directory listing
for scripts/. A source that raises degrades to NO contribution (the
seam contract) — an extension never breaks an index.

Node contract (CR-060 position f16f4106): kind ``Command``, symbol
prefix-namespaced inside the canonical aux id (``make:`` /
``entrypoint:`` / ``script:`` — they can never collide with a real
symbol), ``metadata.family`` marks the palette group. NO edges in v1:
a manifest target does not reliably name one indexed function, and
garbage edges are worse than absent ones.

Cross-project note: manifests are the DEFINING repo's own build/run
surface — they apply to ANY repo carrying them (an engine-marker
foreign repo gets none of the vesma surface, but its OWN Makefile is
its palette — the generic, marker-free half of the composition).
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

from vesma.codegraph.node_sources import (
    SourceContribution,
    aux_node_id,
    register_node_source,
)
from vesma.secrets_detector import detect_secrets
from vesma.storage.code_graph_store import CodeGraphNode

logger = logging.getLogger(__name__)

#: Makefile name precedence — make's own resolution order.
_MAKEFILE_NAMES = ("GNUmakefile", "makefile", "Makefile")
_SCRIPTS_DIR = "scripts"

#: Top-level target line: a name (no leading dot/whitespace, no ``$``),
#: an IMMEDIATE colon (``VAR := x`` is an assignment, ``target: deps``
#: is a rule; ``(?!=)`` splits that hair), then anything. Pattern rules
#: (``%.o:``) are excluded by the first-char class — honest limitation:
#: a generated pattern target is not a callable palette entry.
_TARGET_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_/.%-]*):(?!=)")
_HELP_RE = re.compile(r"##\s*(.+)$")

#: Compaction caps (PG7 spirit): a runaway Makefile or scripts tree
#: cannot flood one publish. The palette sub-budget is the hard gate
#: downstream; these keep the index contribution bounded.
_TARGET_CAP = 128
_SCRIPT_CAP = 64
_ENTRYPOINT_CAP = 16


def _safe(text: str) -> str:
    """PG4 discipline for issued manifest text: a secrets-detector hit
    drops the STRING (the node stays, honestly less decorated)."""
    return text if text and not detect_secrets(text) else ""


def _makefile_targets(base: Path) -> tuple[str, list[tuple[str, str]]]:
    """The first makefile by make's own precedence and its top-level
    targets ``(name, help)`` — deduplicated, ``$``-free, dot-targets
    (``.PHONY``) excluded, ``##`` comment becoming the one-line help.
    A missing/unreadable makefile yields ``("", [])``."""
    for name in _MAKEFILE_NAMES:
        path = base / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return name, []
        targets: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw in text.splitlines():
            if raw.startswith("\t"):  # recipe line, never a target
                continue
            m = _TARGET_RE.match(raw)
            if m is None:
                continue
            target = m.group(1)
            if target in seen:
                continue  # double-colon rules repeat a target — one node
            seen.add(target)
            hm = _HELP_RE.search(raw[m.end() :])
            help_text = _safe(hm.group(1).strip()) if hm else ""
            targets.append((target, help_text))
            if len(targets) >= _TARGET_CAP:
                logger.warning(
                    "codegraph: manifest surface — target cap %d reached for %s",
                    _TARGET_CAP,
                    base,
                )
                break
        return name, targets
    return "", []


def _entrypoints(base: Path) -> list[tuple[str, str]]:
    """``pyproject.toml`` ``[project.scripts]`` as ``(name, target)`` —
    sorted by name, capped; an absent/unparseable table yields []."""
    proj = base / "pyproject.toml"
    if not proj.is_file():
        return []
    try:
        import tomllib

        data = tomllib.loads(proj.read_text(encoding="utf-8", errors="replace"))
    except (ImportError, OSError, ValueError):
        # tomllib raises TOMLDecodeError (a ValueError subclass) on a
        # broken table — an unreadable manifest contributes no entrypoints
        return []
    scripts = data.get("project", {}).get("scripts", {})
    if not isinstance(scripts, dict) or not scripts:
        return []
    rows = sorted(scripts.items())[:_ENTRYPOINT_CAP]
    return [(str(name), str(value)) for name, value in rows]


def _script_files(base: Path) -> list[str]:
    """Direct file entries of ``scripts/`` — sorted, hidden files
    skipped, capped. Directory recursion is v1-out (a palette lists
    runnable entries, not a tree walk)."""
    scripts = base / _SCRIPTS_DIR
    if not scripts.is_dir():
        return []
    try:
        children = sorted(scripts.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    rels = [
        f"{_SCRIPTS_DIR}/{p.name}" for p in children if p.is_file() and not p.name.startswith(".")
    ]
    return rels[:_SCRIPT_CAP]


class ManifestSurfaceSource:
    """A repo's own build/run surface (Makefile, entry points, scripts)
    as ``Command`` nodes — the marker-free, GENERIC half of the palette
    composition."""

    name = "manifest-surface"

    def applies(self, root: str | os.PathLike[str]) -> bool:
        base = Path(os.fspath(root))
        if any((base / name).is_file() for name in _MAKEFILE_NAMES):
            return True
        scripts = base / _SCRIPTS_DIR
        if scripts.is_dir():
            try:
                if any(p.is_file() and not p.name.startswith(".") for p in scripts.iterdir()):
                    return True
            except OSError:
                pass
        return bool(_entrypoints(base))

    def contribute(
        self,
        project: str,
        root: str | os.PathLike[str],
        symbols: Any = None,
    ) -> SourceContribution:
        base = Path(os.fspath(root))
        out = SourceContribution()
        makefile, targets = _makefile_targets(base)
        for target, help_text in targets:
            out.nodes.append(
                CodeGraphNode(
                    id=aux_node_id(project, makefile, f"make:{target}"),
                    project=project,
                    kind="Command",
                    name=f"make {target}",
                    qname=f"make {target}",
                    path=makefile,
                    metadata={"family": "make", "help": help_text},
                )
            )
        for name, value in _entrypoints(base):
            out.nodes.append(
                CodeGraphNode(
                    id=aux_node_id(project, "pyproject.toml", f"entrypoint:{name}"),
                    project=project,
                    kind="Command",
                    name=name,
                    qname=name,
                    path="pyproject.toml",
                    metadata={"family": "entrypoint", "help": value},
                )
            )
        for rel in _script_files(base):
            out.nodes.append(
                CodeGraphNode(
                    id=aux_node_id(project, rel, f"script:{rel}"),
                    project=project,
                    kind="Command",
                    name=rel,
                    qname=rel,
                    path=rel,
                    metadata={"family": "script"},
                )
            )
        return out


#: The module-level singleton the host wiring registers.
MANIFEST_SOURCE = ManifestSurfaceSource()


def register_manifest_source() -> None:
    """Host registration entry point (idempotent). Called from
    ``_ensure_host_node_sources`` — the generic indexer stays
    extension-blind."""
    register_node_source(MANIFEST_SOURCE)


__all__ = ["MANIFEST_SOURCE", "ManifestSurfaceSource", "register_manifest_source"]
