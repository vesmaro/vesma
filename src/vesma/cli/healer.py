"""Phase 2 healer — the recoverable mover for OUR stamped duplicates.

Archcom 2026-12-18 contract v1.1 §3/§4 Phase 2 + amendments A2/A4 (slice
VESMA-R3): the generic mv-engine generalizing ``prune_duplicate_skills``
— OUR stamped duplicates (``vesma-`` prefix + a valid ``vesma-integration``
stamp, inline or sidecar) are RELOCATED, never deleted, into a timestamped
backup directory under the vesma state home of the served home
(``<home>/.local/share/vesma/backups/skills-prune-<UTC>`` — the same
grammar the 6.23.3 prune mover uses, so amendment A4's TTL pattern covers
both). Selection discipline (double ownership proof + duplicate predicate):

- the surface itself must be matrix-marked ``artifact_surface`` (fail-closed:
  unknown or absent classification = never healable) and appear in
  :data:`HEALABLE_SURFACES` — the bounded Phase 2 table keyed on the
  deploy-map surfaces the CLI actually mints today;
- every entry carries BOTH proofs of ownership: the namespaced prefix AND
  a current-generation ``vesma-integration`` stamp (the same discipline as
  the carrier sweep and :meth:`IntegrationManager.prune_duplicate_skills`);
- the DUPLICATE predicate: a live plugin carrier of an OWNING face exists
  on this machine — without it the CLI's flat layer IS the owning channel
  and nothing is a duplicate (a CLI-only machine never loses its skills);
- ``mcp.json`` and every MCP/config file are FORBIDDEN to the healer
  (contract §5 verdict): the sample is skills DIRECTORIES only, and the
  hard guard refuses any matrix surface whose path names an MCP/config
  file even if the matrix lies about its classification (defence in
  depth, pinned by tests);
- TOCTOU discipline (CWE-367, contract §5): the stamp is RE-READ at move
  time, the transfer is an atomic ``os.rename`` of whole artifact
  directories within one filesystem (an ``EXDEV`` fallback is refused per
  entry, loudly), and the report carries the honest «verify after
  restart» label — live-process detection is impossible (``ps`` is
  forbidden, incident 5ba7f25e).

The post-heal verifier is COMPOSITE (contract §3, binding): (1) stamp
inventory — zero remaining stamped duplicates of our prefixes on the
healed surfaces (planned-skip names tolerated), journal completeness;
(2) our MCP server probe — ``initialize`` + ``tools/list`` > 0 via a
bounded subprocess probe (injectable seam for tests); (3) presence of our
faces — the owning-face carriers are still detected and actually carry a
vesma skills payload (the heal happened because they own the layer — a
carrier without a payload would make the heal wrong, so this is RED, not
a note); (4) the expected-degradation whitelist (google-workspace without
OAuth, jira-tempo without token — reachability/identity probes, never
functionality) is report-only and can never fail the batch. ANY red leg
→ automatic rollback: every moved entry is renamed back (reverse order),
the journal records the rollback, the report is a loud defect (exit 1).

Amendment A4 (TTL): timestamped backup directories older than
:data:`HEALER_BACKUP_TTL_DAYS` are purged at every healer run — explicit
command only, never in the background — and ONLY our namespaced backup
directories (name-grammar match + ownership proof inside: stamped content,
our manifest, or an empty shell); live surfaces are never touched. The
purge is journaled app-only (the original transfer lines remain).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from vesma.cli.integration import (
    ALL_CARRIER_FACES,
    VESMA_SKILL_PREFIX,
    IntegrationManager,
    discover_carriers,
)
from vesma.him import reader as him_reader

__all__ = [
    "BACKUPS_ROOT_PARTS",
    "EXPECTED_DEGRADED",
    "HEALABLE_SURFACES",
    "HEALER_BACKUP_TTL_DAYS",
    "HEAL_JOURNAL_NAME",
    "HEAL_RUN_MANIFEST_NAME",
    "HealEntryPlan",
    "HealOutcome",
    "HealPlan",
    "HealSurfacePlan",
    "Healer",
    "McpProbeResult",
    "TtlPurgePlan",
    "probe_mcp_server",
]

# ── Constants ─────────────────────────────────────────────────────────────────

#: Amendment A4: backup directories older than this are purged by the
#: healer (explicit command only, never background).
HEALER_BACKUP_TTL_DAYS = 14

#: The vesma state-home backup root (served-home relative parts).
BACKUPS_ROOT_PARTS: tuple[str, ...] = (".local", "share", "vesma", "backups")

#: Append-only healer journal (JSONL) at the backups root: one line per
#: move / rollback / TTL purge. Never rewritten, never truncated.
HEAL_JOURNAL_NAME = "heal-journal.jsonl"

#: Per-run manifest written INSIDE the run's backup directory (the
#: P3-review tail: a partial batch always leaves a complete record).
HEAL_RUN_MANIFEST_NAME = "heal-run.manifest.json"

#: A4 namespace grammar for OUR backup directories
#: (``skills-prune-<UTC>``, future ``<kind>-prune-<UTC>``).
_PRUNE_DIR_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*-prune-\d{8}T\d{6}Z$")

#: The bounded Phase 2 healable surface table: matrix-marked
#: ``artifact_surface`` skills paths → the carrier faces that OWN the
#: layer when live (the duplicate predicate). ``~/.agents/skills`` is the
#: compat layer every hub face compat-reads (deploy-gate parity:
#: ``AGENTS_COMPAT_SKILL_TARGETS`` rides ALL_CARRIER_FACES);
#: ``~/.copilot/skills`` is the copilot-harness native story — the A2
#: triple-surface retire: the two vscode-copilot plugin-store faces own it.
HEALABLE_SURFACES: dict[str, frozenset[str]] = {
    "~/.agents/skills": ALL_CARRIER_FACES,
    "~/.copilot/skills": frozenset({"vscode", "copilot-store"}),
}

#: The expected-degradation whitelist (contract §3 verifier leg 4):
#: reachability/identity probes only, never functionality. Report-only —
#: these components live in harness MCP configs the healer NEVER touches,
#: so their state is unchanged by a heal and can never fail the batch.
EXPECTED_DEGRADED: tuple[str, ...] = (
    "google-workspace (no OAuth credentials)",
    "jira-tempo (no token)",
)


def _is_forbidden_surface_path(resolved: Path, declared: str) -> str | None:
    """Hard mcp/config refusal reason, or None when the path is clean.

    Contract §5: ``mcp.json`` is FORBIDDEN to the healer in its entirety
    (the SecE verdict — the main corruption vector is closed structurally).
    Defence in depth: even if a hub authoring bug or a tampered matrix
    marked an MCP/config file as an ``artifact_surface``, the healer
    refuses it HERE, before any plan or move.
    """
    lowered = declared.lower()
    name = resolved.name.lower()
    if "mcp" in name or "mcp" in lowered:
        return "MCP/config file — forbidden to the healer (contract §5)"
    if resolved.suffix.lower() in {".json", ".toml", ".yaml", ".yml"}:
        return "config file — the healable sample is skills directories only"
    return None


def _tree_checksum(root: Path) -> str:
    """sha256 over a canonical manifest of the moved tree (journal proof).

    Sorted relative paths + per-file sha256 (payload bytes); directory
    symlinks are NOT descended (P3-review symlink guard) and broken
    entries contribute only their name. Deterministic across runs.
    """
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if not p.is_symlink() or p.is_file()):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink() or not path.is_file():
            digest.update(f"{rel}\x00link\n".encode())
            continue
        try:
            payload = path.read_bytes()
        except OSError:
            digest.update(f"{rel}\x00unreadable\n".encode())
            continue
        digest.update(rel.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(hashlib.sha256(payload).digest())
    return digest.hexdigest()


@dataclass(frozen=True)
class McpProbeResult:
    """Outcome of one bounded MCP-server probe (verifier leg 2)."""

    ok: bool
    tools: int
    detail: str


@dataclass(frozen=True)
class HealEntryPlan:
    """One planned relocation: source entry → backup-relative name."""

    source: Path
    dest_name: str
    checksum: str


@dataclass(frozen=True)
class TtlPurgePlan:
    """One expired A4 backup directory scheduled for deletion."""

    path: Path
    age_days: int
    proof: str


@dataclass(frozen=True)
class HealSurfacePlan:
    """Plan for one healable surface: entries, skips, carrier verdict."""

    declared: str
    resolved: Path
    owning_faces: frozenset[str]
    entries: tuple[HealEntryPlan, ...] = ()
    skipped: tuple[str, ...] = ()
    carrier_present: bool = False


@dataclass(frozen=True)
class HealPlan:
    """The full dry-run plan: surfaces, TTL purges, refusals, out-of-scope.

    ``kept_foreign`` carries the A4 keep-with-warning rows: backup-root
    directories the purge did NOT touch (a grammar-matched directory that
    fails the ownership proof, or a foreign-named directory that never
    was ours) — kept AND named, never silently ignored.
    """

    matrix_schema_version: int
    surfaces: tuple[HealSurfacePlan, ...] = ()
    purges: tuple[TtlPurgePlan, ...] = ()
    refusals: tuple[str, ...] = ()
    out_of_scope: tuple[str, ...] = ()
    kept_foreign: tuple[str, ...] = ()


#: The always-on TOCTOU honesty label (contract §3): live-process detection
#: is impossible (ps is forbidden, incident 5ba7f25e), so every heal report
#: — dry-run and applied — carries the «verify after restart» note.
RESTART_NOTE = (
    "verify after restart: live harnesses may cache skill listings — "
    "process detection is impossible by design (ps is forbidden)"
)


@dataclass
class HealOutcome:
    """The apply result: what moved, what was verified, what rolled back."""

    moved: list[tuple[Path, Path]] = field(default_factory=list)
    purged: list[Path] = field(default_factory=list)
    skipped_rows: list[str] = field(default_factory=list)
    verify_legs: dict[str, str] = field(default_factory=dict)
    rolled_back: bool = False
    defect: str | None = None
    un_restored: list[tuple[Path, Path]] = field(default_factory=list)
    journal_path: Path | None = None
    manifest_path: Path | None = None
    restart_note: str = RESTART_NOTE


#: JSON-RPC over the newline-delimited stdio transport (the MCP SDK's
#: stdio server). Bounded: one initialize, one tools/list, hard timeout.
_PROBE_TIMEOUT_S = 15


def _probe_request_lines() -> str:
    """The two JSON-RPC payloads the probe writes to the server's stdin."""
    initialize = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "vesma-healer-probe", "version": "0.0.0"},
            },
        }
    )
    initialized = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
    tools_list = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    return f"{initialize}\n{initialized}\n{tools_list}\n"


def _parse_tools_count(stdout: bytes | str) -> int:
    """tools/list result tool count (0 when absent or malformed)."""
    text = stdout.decode("utf-8", errors="replace") if isinstance(stdout, bytes) else stdout
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        result = message.get("result") if isinstance(message, dict) else None
        if isinstance(result, dict) and isinstance(result.get("tools"), list):
            return len(result["tools"])
    return 0


def probe_mcp_server(
    vesma_bin: str | None = None, timeout_s: int = _PROBE_TIMEOUT_S
) -> McpProbeResult:
    """Composite-verifier leg 2: initialize + tools/list > 0 (contract §3).

    Spawns our MCP server (``vesma mcp-server``, stdio JSON-RPC), performs
    the initialize handshake and counts the tools. Bounded hard timeout —
    a hung server is a failed leg (rollback, loud defect), never a hang.
    """
    resolved = vesma_bin or shutil.which("vesma")
    if resolved is None:
        return McpProbeResult(False, 0, "vesma binary not found on PATH")
    try:
        completed = subprocess.run(
            [resolved, "mcp-server"],
            input=_probe_request_lines().encode("utf-8"),
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        detail = f"probe failed: {type(exc).__name__}"
        if isinstance(exc, subprocess.TimeoutExpired) and exc.stdout:
            detail += f" (tools={_parse_tools_count(exc.stdout)})"
        return McpProbeResult(False, 0, detail)
    tools = _parse_tools_count(completed.stdout)
    if completed.returncode != 0:
        return McpProbeResult(False, tools, f"mcp-server exited rc={completed.returncode}")
    if tools <= 0:
        return McpProbeResult(False, tools, "tools/list returned no tools")
    return McpProbeResult(True, tools, f"initialize ok, tools/list = {tools} tool(s)")


# ── The Healer ────────────────────────────────────────────────────────────────


class Healer:
    """Phase 2 duplicate healer: plan (dry-run) → apply → verify → rollback.

    Selection, TOCTOU discipline and the composite verifier follow the
    archcom contract v1.1 §3/§4 (Phase 2) + amendments A2/A4; the class
    docstring of this module carries the full binding text. Machine
    discipline: EVERY mutation is an ``os.rename`` into the run's backup
    directory (100% mv, 0 rm, 0 edits of foreign content), every rename
    is journaled before the next one runs, and any red verifier leg rolls
    the batch back in reverse order — a heal that cannot prove the
    machine healthy afterwards restores the pre-heal state.
    """

    def __init__(
        self,
        home: Path,
        *,
        version: str,
        matrix_root: Path | None = None,
        mcp_probe: Callable[[], McpProbeResult] | None = None,
    ) -> None:
        self.home = home
        self.version = version
        self.matrix_root = matrix_root
        self._mcp_probe: Callable[[], McpProbeResult] = mcp_probe or probe_mcp_server

    # ── paths ────────────────────────────────────────────────────────────────

    @property
    def backups_root(self) -> Path:
        """The vesma state-home backup root of the served home (A4 scope)."""
        return self.home.joinpath(*BACKUPS_ROOT_PARTS)

    @property
    def journal_path(self) -> Path:
        """The append-only JSONL heal journal at the backups root."""
        return self.backups_root / HEAL_JOURNAL_NAME

    def _resolve_surface(self, declared_key: str) -> Path | None:
        """A matrix ``~/``-path (trailing slash stripped) under the served home.

        Only home-tree surfaces are healable: the matrix forbids absolute
        paths and ``..`` at load time, so a ``~/...`` key maps to exactly
        one path under ``self.home``; any other shape (``<workspace>/…``)
        is out of the healer's home-tree scope and reads as ``None``.
        """
        if not declared_key.startswith("~/"):
            return None
        return self.home / declared_key[2:]

    # ── journal (append-only JSONL) ──────────────────────────────────────────

    def _journal_append(
        self,
        *,
        run_id: str,
        action: str,
        surface: str,
        source: str,
        dest: str,
        checksum: str,
    ) -> None:
        """One journal line, flushed and fsynced before the caller proceeds."""
        record = {
            "ts": datetime.now(UTC).isoformat(),
            "run_id": run_id,
            "action": action,
            "surface": surface,
            "source": source,
            "dest": dest,
            "checksum": checksum,
            "version": self.version,
        }
        self.backups_root.mkdir(parents=True, exist_ok=True)
        with self.journal_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    # ── plan (dry-run) ───────────────────────────────────────────────────────

    def plan(self) -> HealPlan:
        """Build the dry-run plan. Matrix refusal raises (fail-closed).

        Raises:
            him_reader.HIMError: the vendored matrix is absent, corrupt or
                guarded out — the healer refuses the whole run (contract:
                every HIM feature fails closed on the schema guard).
        """
        matrix = him_reader.load_him_matrix(self.matrix_root)
        sightings = discover_carriers(self.home)
        faces_seen = frozenset(s.face for s in sightings)

        surfaces: dict[str, HealSurfacePlan] = {}
        refusals: list[str] = []
        out_of_scope: list[str] = []
        for harness in matrix.harnesses:
            for surface in harness.surfaces:
                if surface.kind != "skills":
                    continue
                if surface.effective_state_class != him_reader.ARTIFACT_SURFACE:
                    continue
                if surface.mutability != "writable":
                    continue
                key = surface.path.rstrip("/")
                if key in surfaces:
                    continue  # dual-harness declaration — heal once
                resolved = self._resolve_surface(key)
                if resolved is None:
                    continue  # <workspace>/… shapes are outside the home tree
                reason = _is_forbidden_surface_path(resolved, key)
                if reason is not None:
                    # Defence in depth (contract §5): the matrix claimed
                    # artifact_surface, the guard refuses the row anyway.
                    refusals.append(f"{key}: {reason}")
                    continue
                owning_faces = HEALABLE_SURFACES.get(key)
                if owning_faces is None:
                    # Honest Phase 2 boundary: matrix-marked artifact
                    # surfaces OUTSIDE the bounded healable table — their
                    # stamped entries are named, never touched.
                    out_of_scope.extend(self._out_of_scope_rows(key, resolved))
                    surfaces[key] = HealSurfacePlan(
                        declared=key,
                        resolved=resolved,
                        owning_faces=frozenset(),
                        carrier_present=False,
                    )
                    continue
                carrier_present = bool(faces_seen & owning_faces)
                if carrier_present:
                    # The DUPLICATE predicate gates entry planning: without
                    # a live owning carrier the flat layer IS the owner and
                    # nothing is a duplicate (a CLI-only machine never
                    # loses its skills) — entries are not even enumerated.
                    entries, skipped = self._plan_surface_entries(resolved)
                else:
                    entries, skipped = (), ()
                surfaces[key] = HealSurfacePlan(
                    declared=key,
                    resolved=resolved,
                    owning_faces=owning_faces,
                    entries=entries,
                    skipped=skipped,
                    carrier_present=carrier_present,
                )
        return HealPlan(
            matrix_schema_version=matrix.schema_version,
            surfaces=tuple(surfaces.values()),
            purges=self._plan_ttl_purges(),
            refusals=tuple(refusals),
            out_of_scope=tuple(out_of_scope),
            kept_foreign=self._plan_kept_foreign(),
        )

    def _plan_surface_entries(
        self, resolved: Path
    ) -> tuple[tuple[HealEntryPlan, ...], tuple[str, ...]]:
        """Top-level duplicate candidates + tolerated skips of one surface.

        The DUPLICATE predicate is PRESENCE, not freshness (the deploy
        gate's discipline): an owning carrier must exist for the surface
        to be healable at all (checked by the caller); the entries are
        then the ``vesma-``-prefixed, currently-stamped top-level items.
        Everything else is named as a tolerated skip — user property or
        unstamped — and the post-heal verifier forgives exactly these
        names when it re-inventories the surface.
        """
        entries: list[HealEntryPlan] = []
        skipped: list[str] = []
        if not resolved.is_dir():
            return (), ()
        for entry in sorted(resolved.iterdir()):
            if entry.name.startswith(
                VESMA_SKILL_PREFIX
            ) and IntegrationManager._entry_is_stamped_vesma(entry):
                entries.append(
                    HealEntryPlan(
                        source=entry, dest_name=entry.name, checksum=_tree_checksum(entry)
                    )
                )
            else:
                skipped.append(entry.name)
        return tuple(entries), tuple(skipped)

    def _out_of_scope_rows(self, key: str, resolved: Path) -> list[str]:
        """Named-but-untouched rows for stamped entries on out-of-table surfaces."""
        rows: list[str] = []
        if not resolved.is_dir():
            return rows
        for entry in sorted(resolved.iterdir()):
            if entry.name.startswith(
                VESMA_SKILL_PREFIX
            ) and IntegrationManager._entry_is_stamped_vesma(entry):
                rows.append(
                    f"{key}: stamped '{entry.name}' is outside the Phase 2 healable table "
                    "(matrix-marked artifact_surface, surface not healable yet) — left untouched"
                )
        return rows

    # ── apply ────────────────────────────────────────────────────────────────

    def apply(self, plan: HealPlan) -> HealOutcome:
        """Execute the plan: TTL purge → move batch → manifest → verify.

        Any red verifier leg rolls the whole batch back (reverse-order
        ``os.rename``), journals the rollback and returns a LOUD defect —
        the caller must treat the machine as untouched-but-defective and
        exit non-zero (contract §4: smoke green or auto-rollback).
        """
        outcome = HealOutcome(journal_path=self.journal_path)
        self._apply_ttl_purges(plan, outcome)
        total_entries = sum(len(surface.entries) for surface in plan.surfaces)
        if total_entries == 0:
            return outcome

        run_id = f"heal-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        backup_dir = self._backup_dir()
        backup_dir.mkdir(parents=True, exist_ok=True)

        healed_surfaces = [surface for surface in plan.surfaces if surface.entries]
        tolerated_by_surface: dict[str, set[str]] = {}
        for surface in healed_surfaces:
            tolerated_by_surface[surface.declared] = set(surface.skipped)
        for surface in healed_surfaces:
            for entry in surface.entries:
                dest = self._unique_dest(backup_dir, entry.dest_name)
                skip = self._toctou_recheck(entry, surface.declared)
                if skip is not None:
                    tolerated_by_surface[surface.declared].add(entry.dest_name)
                    outcome.skipped_rows.append(skip)
                    continue
                try:
                    os.rename(entry.source, dest)
                except OSError as exc:
                    tolerated_by_surface[surface.declared].add(entry.dest_name)
                    outcome.skipped_rows.append(
                        f"{surface.declared}: '{entry.dest_name}' NOT moved — rename failed "
                        f"({type(exc).__name__}); entry left in place (honest skip, no crash)"
                    )
                    continue
                self._journal_append(
                    run_id=run_id,
                    action="move",
                    surface=surface.declared,
                    source=str(entry.source),
                    dest=str(dest),
                    checksum=entry.checksum,
                )
                outcome.moved.append((entry.source, dest))

        outcome.manifest_path = self._write_manifest(
            backup_dir, run_id=run_id, moved=outcome.moved, skipped=outcome.skipped_rows
        )

        legs, red_leg = self._verify(
            run_id=run_id,
            healed_surfaces=tuple(healed_surfaces),
            tolerated=tolerated_by_surface,
            moved=tuple(outcome.moved),
        )
        outcome.verify_legs = legs
        if red_leg is not None:
            outcome.rolled_back = True
            outcome.defect = f"post-heal verify FAILED ({red_leg}) — batch rolled back"
            self._rollback(run_id=run_id, moved=outcome.moved, outcome=outcome)
        return outcome

    def _backup_dir(self) -> Path:
        """Timestamped backup directory for this run (the prune grammar)."""
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        return self.backups_root / f"skills-prune-{stamp}"

    @staticmethod
    def _unique_dest(backup_dir: Path, name: str) -> Path:
        """A collision-free destination inside the run's backup directory."""
        dest = backup_dir / name
        suffix = 2
        while dest.exists():
            dest = backup_dir / f"{name}-{suffix}"
            suffix += 1
        return dest

    def _toctou_recheck(self, entry: HealEntryPlan, surface: str) -> str | None:
        """Re-prove ownership at move time (CWE-367 discipline). None = still ours."""
        if not entry.source.exists():
            return (
                f"{surface}: '{entry.dest_name}' vanished between plan and apply "
                "(TOCTOU) — skipped, nothing moved"
            )
        if not entry.source.name.startswith(VESMA_SKILL_PREFIX) or (
            not IntegrationManager._entry_is_stamped_vesma(entry.source)
        ):
            return (
                f"{surface}: '{entry.dest_name}' no longer provably ours at move time "
                "(TOCTOU stamp re-read failed) — skipped, nothing moved"
            )
        return None

    def _write_manifest(
        self,
        backup_dir: Path,
        *,
        run_id: str,
        moved: list[tuple[Path, Path]],
        skipped: list[str],
    ) -> Path:
        """The per-run record INSIDE the backup dir (P3-review tail: a
        partial batch always leaves a complete record of what moved)."""
        manifest = {
            "run_id": run_id,
            "version": self.version,
            "created": datetime.now(UTC).isoformat(),
            "backup_dir": str(backup_dir),
            "moved": [
                {"source": str(src), "dest": str(dest), "checksum": _tree_checksum(dest)}
                for src, dest in moved
            ],
            "skipped": skipped,
        }
        path = backup_dir / HEAL_RUN_MANIFEST_NAME
        path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return path

    # ── composite verifier (contract §3, binding) ─────────────────────────────

    def _verify(
        self,
        *,
        run_id: str,
        healed_surfaces: tuple[HealSurfacePlan, ...],
        tolerated: dict[str, set[str]],
        moved: tuple[tuple[Path, Path], ...],
    ) -> tuple[dict[str, str], str | None]:
        """Run the four legs. Returns (leg reports, first red leg or None)."""
        legs: dict[str, str] = {}
        legs["1-stamps-journal"] = self._verify_stamps(run_id, healed_surfaces, tolerated, moved)
        probe = self._mcp_probe()
        legs["2-mcp-probe"] = (
            f"OK: MCP server healthy ({probe.detail})"
            if probe.ok
            else f"RED: MCP probe failed — {probe.detail}"
        )
        legs["3-carrier-presence"] = self._verify_presence(healed_surfaces)
        legs["4-expected-degraded"] = (
            "report-only: expected-degradation whitelist ("
            + "; ".join(EXPECTED_DEGRADED)
            + ") lives in MCP configs the healer never touches — state unchanged by this heal"
        )
        for name, report in legs.items():
            if report.startswith("RED") or report.startswith("FAIL"):
                return legs, name
        return legs, None

    def _verify_stamps(
        self,
        run_id: str,
        healed_surfaces: tuple[HealSurfacePlan, ...],
        tolerated: dict[str, set[str]],
        moved: tuple[tuple[Path, Path], ...],
    ) -> str:
        """Leg 1: zero remaining stamped duplicates + journal completeness."""
        leftovers: list[str] = []
        for surface in healed_surfaces:
            skip = tolerated.get(surface.declared, set())
            if not surface.resolved.is_dir():
                continue
            for entry in sorted(surface.resolved.iterdir()):
                if entry.name in skip:
                    continue
                if entry.name.startswith(VESMA_SKILL_PREFIX) and (
                    IntegrationManager._entry_is_stamped_vesma(entry)
                ):
                    leftovers.append(f"{surface.declared}/{entry.name}")
        if leftovers:
            return f"RED: stamped duplicates remain after the heal: {', '.join(leftovers)}"
        journaled = self._journal_move_dests(run_id)
        missing = [str(dest) for _src, dest in moved if str(dest) not in journaled]
        if missing:
            return f"RED: journal incomplete — {len(missing)} move(s) without a journal line"
        return (
            f"OK: no stamped duplicates remain on {len(healed_surfaces)} healed surface(s); "
            f"journal complete for {len(moved)} move(s) (run {run_id})"
        )

    def _journal_move_dests(self, run_id: str) -> set[str]:
        """Destination paths journaled as moves of this run (empty if unreadable)."""
        dests: set[str] = set()
        try:
            lines = self.journal_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return dests
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("run_id") == run_id and record.get("action") == "move":
                dest = record.get("dest")
                if isinstance(dest, str):
                    dests.add(dest)
        return dests

    def _verify_presence(self, healed_surfaces: tuple[HealSurfacePlan, ...]) -> str:
        """Leg 3: the owning carriers still exist AND carry a skills payload.

        We healed BECAUSE these carriers own the layer — a carrier whose
        root carries no ``skills/`` payload would mean we treated a false
        owner, so this leg is RED and rolls the batch back.
        """
        faces: set[str] = set()
        for surface in healed_surfaces:
            faces.update(surface.owning_faces)
        if not faces:
            return "OK: no owning faces to re-probe (nothing moved)"
        owning = [s for s in discover_carriers(self.home) if s.face in faces]
        if not owning:
            return f"RED: no owning-face carrier detected after the heal (faces: {sorted(faces)})"
        with_payload = [
            s
            for s in owning
            if (s.carrier.root / "skills").is_dir() and any((s.carrier.root / "skills").iterdir())
        ]
        if not with_payload:
            return (
                "RED: owning carrier(s) detected but none carries a vesma-skills payload "
                f"(faces: {sorted(s.face for s in owning)}) — heal ran under a false owner"
            )
        return (
            "OK: "
            + ", ".join(sorted({f"{s.face}@{s.home}" for s in with_payload}))
            + " still detected with a vesma-skills payload"
        )

    def _rollback(
        self, *, run_id: str, moved: list[tuple[Path, Path]], outcome: HealOutcome
    ) -> None:
        """Reverse-order restore of the batch; unrestorable pairs are LOUD."""
        for src, dest in reversed(moved):
            if not dest.exists():
                outcome.un_restored.append((src, dest))
                continue
            try:
                os.rename(dest, src)
            except OSError:
                outcome.un_restored.append((src, dest))
                continue
            self._journal_append(
                run_id=run_id,
                action="rollback",
                surface=src.parent.as_posix(),
                source=str(dest),
                dest=str(src),
                checksum="",
            )

    # ── amendment A4: backup TTL purge (explicit command, never background) ───

    def _plan_ttl_purges(self) -> tuple[TtlPurgePlan, ...]:
        """Expired A4 backup directories, proven ours, scheduled for deletion.

        Age comes FROM THE NAME (never mtime — renames and restores must
        not refresh the clock). Ownership proof before anything is
        scheduled: a heal-run manifest, stamped content, or an empty
        shell; a grammar-matched directory with foreign content is KEPT
        and warned (:meth:`_plan_kept_foreign`), never deleted.
        """
        if not self.backups_root.is_dir():
            return ()
        now = datetime.now(UTC)
        purges: list[TtlPurgePlan] = []
        for child in sorted(self.backups_root.iterdir()):
            if not child.is_dir() or not _PRUNE_DIR_RE.match(child.name):
                continue
            parsed = self._dir_age_days(child.name, now)
            if parsed is None or parsed <= HEALER_BACKUP_TTL_DAYS:
                continue
            proof = self._ownership_proof(child)
            if proof is None:
                continue  # foreign content in a our-grammar name: kept + warned below
            purges.append(TtlPurgePlan(path=child, age_days=parsed, proof=proof))
        return tuple(purges)

    @staticmethod
    def _dir_age_days(name: str, now: datetime) -> int | None:
        """Age in whole days parsed from the ``<…>-prune-<UTC>`` name."""
        raw = name.rsplit("-", 1)[-1]
        try:
            stamped = datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        except ValueError:
            return None
        return (now - stamped).days

    def _ownership_proof(self, candidate: Path) -> str | None:
        """Proof the backup directory is OURS, or None (foreign content)."""
        try:
            children = sorted(candidate.iterdir())
        except OSError:
            return None
        if not children:
            return "empty backup shell"
        if (candidate / HEAL_RUN_MANIFEST_NAME).is_file():
            return "heal-run manifest present"
        for child in children:
            if child.name.startswith(VESMA_SKILL_PREFIX) and (
                IntegrationManager._entry_is_stamped_vesma(child)
            ):
                return "stamped vesma-* content"
        return None

    def _plan_kept_foreign(self) -> tuple[str, ...]:
        """A4 keep-with-warning rows: backup-root entries we do NOT purge."""
        rows: list[str] = []
        if not self.backups_root.is_dir():
            return tuple(rows)
        for child in sorted(self.backups_root.iterdir()):
            if child == self.journal_path:
                continue
            if child.is_dir() and _PRUNE_DIR_RE.match(child.name):
                parsed = self._dir_age_days(child.name, datetime.now(UTC))
                if (
                    parsed is not None
                    and parsed > HEALER_BACKUP_TTL_DAYS
                    and (self._ownership_proof(child) is None)
                ):
                    rows.append(
                        f"{child.name}: older than {HEALER_BACKUP_TTL_DAYS}d but ownership "
                        "proof failed (foreign content) — KEPT, not purged"
                    )
                continue
            kind = "directory" if child.is_dir() else "file"
            rows.append(
                f"{child.name}: {kind} in the vesma backups root does not match the "
                "healer/prune namespace grammar — KEPT (never purge what we cannot prove ours)"
            )
        return tuple(rows)

    def _apply_ttl_purges(self, plan: HealPlan, outcome: HealOutcome) -> None:
        """Execute the scheduled purges: journal line FIRST, then rmtree."""
        if not plan.purges:
            return
        run_id = f"ttl-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        for purge in plan.purges:
            self._journal_append(
                run_id=run_id,
                action="ttl-purge",
                surface="<backups-root>",
                source=str(purge.path),
                dest="<removed>",
                checksum=f"age={purge.age_days}d; proof={purge.proof}",
            )
            try:
                shutil.rmtree(purge.path)
            except OSError as exc:
                outcome.skipped_rows.append(
                    f"TTL purge of {purge.path.name} failed ({type(exc).__name__}) — "
                    "journalled, directory left in place"
                )
                continue
            outcome.purged.append(purge.path)
