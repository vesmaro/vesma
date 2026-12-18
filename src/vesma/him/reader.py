"""HIM reader — loader for the vendored harness integration matrix.

Owns the three load-time invariants the archcom contract binds to vesma
(decision 585541ec + amendment v1.1 §8, 2026-12-18):

- **No runtime fetch.** The vendored copy is the only source; provenance
  (hub merge SHA + snapshot SHA-256) lives in ``integrations/him-pin.yaml``
  and is enforced by the vendor pin test.
- **Light runtime validation.** The hub's JSON Schema is normative; this
  loader re-checks the structural minimum so a corrupted or hand-edited
  vendored copy fails loudly instead of feeding garbage to reporters.
  Unknown fields are ignored (forward-tolerant); an unknown
  ``state_class`` token defaults to :data:`VENDOR_STATE` (the fail-safe
  classification default, amendment A2: unknown = vendor_state).
- **schema_version guard.** The reader positively knows exactly ONE
  schema version (:data:`KNOWN_SCHEMA_MAJOR`) — reader and vendored copy
  ship in the same release, so any other version (higher, lower or
  non-integer) means corruption or tampering and raises
  :class:`HIMSchemaGuardError`: every HIM feature refuses, fail-closed.
  Phase 0 is read-only, so installation never depends on the matrix and
  never degrades — only HIM reporting is refused.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

#: The one matrix schema version this build positively knows — v2, the
#: hub's amendment round (state_class, ownership, discovery faces,
#: mutability). Reader and vendored copy ship in the same release; any
#: other value (higher = semantics this build cannot interpret,
#: lower/unknown = corruption or tampering) refuses fail-closed.
KNOWN_SCHEMA_MAJOR = 2

#: Closed ``state_class`` list (amendment A2): ``vendor_state`` surfaces
#: are read-only forever (only the owning vendor channel may write); an
#: ``artifact_surface`` carries vesma-stamped artifacts, healable by the
#: Phase 2 healer. Unknown tokens classify as vendor_state (fail-safe).
VENDOR_STATE = "vendor_state"
ARTIFACT_SURFACE = "artifact_surface"
STATE_CLASSES = frozenset({VENDOR_STATE, ARTIFACT_SURFACE})

#: ``managed_by`` enum (ADR-0058).
MANAGED_BY = frozenset({"integration", "plugin", "external", "user"})

#: ``tool_naming`` tokens per face (amendment round, per-face v0 field).
TOOL_NAMING = frozenset({"bare", "plugin_prefixed"})

#: ``mutability`` tokens (v2): read_only = vendor writes only, forever;
#: writable = artifact surface. Unknown tokens warn, reported verbatim.
MUTABILITY = frozenset({"read_only", "writable"})


class HIMError(Exception):
    """Base class for HIM matrix load failures."""


class HIMUnavailableError(HIMError):
    """The vendored matrix is absent, unreadable or structurally invalid."""


class HIMSchemaGuardError(HIMError, ValueError):
    """The matrix schema_version is missing, unknown or newer than known.

    Distinct from :class:`HIMUnavailableError` because the file may be
    present and well-formed — the READER refuses it (fail-closed) for
    version reasons, a different defect class than a corrupt copy.
    """

    __slots__ = ()


@dataclass(frozen=True)
class HimSource:
    """Off-docs provenance of a harness entry (contract §3).

    ``extra_urls`` from the hub shape is deliberately not modeled —
    unknown fields stay forward-tolerant and unused.
    """

    url: str
    verified: str


@dataclass(frozen=True)
class HimDiscovery:
    """One face pair of a surface: who READS it and who OWNS it (§3)."""

    reader_face: str
    owner_face: str | None
    precedence: int | None


@dataclass(frozen=True)
class HimSurface:
    """One canonical customisation surface of one harness (contract §3).

    ``state_class`` follows amendment A2: absent or unknown tokens read
    as vendor_state (fail-safe default). ``owner_face`` defaults to
    ``reader_face`` for single-face surfaces.
    """

    kind: str
    path: str
    scope: str | None
    state_class: str
    mutability: str | None
    managed_by: str | None
    ownership_note: str | None
    discovery: tuple[HimDiscovery, ...]
    version_source: str | None
    tool_naming: str | None

    @property
    def effective_state_class(self) -> str:
        """Fail-closed classification: unknown tokens read as vendor_state."""
        return self.state_class if self.state_class in STATE_CLASSES else VENDOR_STATE

    @property
    def faces(self) -> tuple[str, ...]:
        """Distinct reader faces declared by this surface's discovery."""
        seen: dict[str, None] = {}
        for d in self.discovery:
            seen.setdefault(d.reader_face, None)
        return tuple(seen)

    @property
    def is_dual_face(self) -> bool:
        """True when more than one distinct reader face is declared."""
        return len(self.faces) > 1


@dataclass(frozen=True)
class HimHarness:
    """One harness entry of the matrix."""

    name: str
    revision: str | None
    source: HimSource | None
    surfaces: tuple[HimSurface, ...]


@dataclass(frozen=True)
class HimMatrix:
    """The loaded vendored matrix (validated, guard passed)."""

    schema_version: int
    harnesses: tuple[HimHarness, ...]
    #: Non-fatal load notes (unknown enum tokens, ...) — surfaced by the
    #: doctor section, never silently dropped.
    warnings: tuple[str, ...] = ()


def resolve_him_matrix(pack_root: Path | None = None) -> Path | None:
    """Locate the vendored ``him.json`` across install layouts.

    Mirrors the pack-root ladder of
    :func:`vesma.cli.integration._resolve_pack_targets`: explicit pack
    root first (tests), source-tree layout, installed-package layout via
    ``importlib.resources``, upward search, CWD fallback. Returns
    ``None`` when the file is simply not vendored yet — the honest
    "not shipped" state, distinct from a broken vendored copy.
    """
    candidates: list[Path] = []
    if pack_root is not None:
        candidates.append(pack_root / "him.json")
    here = Path(__file__).resolve()
    # src/vesma/him/reader.py → up 4 levels = repo/pack root (same depth
    # as src/vesma/cli/integration.py).
    candidates.append(here.parents[3] / "integrations" / "him.json")
    try:
        from importlib.resources import files

        candidates.append(Path(str(files("vesma") / "integrations" / "him.json")))
    except (ImportError, ModuleNotFoundError, FileNotFoundError):
        pass
    for parent in here.parents:
        candidates.append(parent / "integrations" / "him.json")
    candidates.append(Path.cwd() / "integrations" / "him.json")
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _require_str(value: object, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise HIMUnavailableError(f"matrix field {what} must be a non-empty string")
    return value


def _opt_str(value: object, what: str, default: str | None = None) -> str | None:
    if value is None:
        return default
    if not isinstance(value, str) or not value:
        raise HIMUnavailableError(f"matrix field {what} must be a non-empty string when present")
    return value


def _check_path_safety(path: str, what: str) -> None:
    """Enforce the schema's path-safety rule (no absolute paths, no ``..``).

    A matrix entry pointing outside the served home tree is either a hub
    authoring bug or tampering — both must fail the load, loudly.
    """
    if path.startswith("/") or path.startswith("\\") or (len(path) > 1 and path[1] == ":"):
        raise HIMUnavailableError(f"matrix surface path must be relative: {what} = {path!r}")
    parts = Path(path).parts
    if not parts:
        raise HIMUnavailableError(f"matrix surface path is empty: {what}")
    if ".." in parts:
        raise HIMUnavailableError(f"matrix surface path must not contain '..': {what} = {path!r}")


def _parse_state_class(value: object, what: str, warnings: list[str]) -> str:
    if value is None:
        return VENDOR_STATE
    if not isinstance(value, str) or not value:
        raise HIMUnavailableError(f"matrix field {what} must be a non-empty string when present")
    if value not in STATE_CLASSES:
        warnings.append(f"{what}: unknown state_class {value!r} — treated as vendor_state")
    return value


def _parse_surface(harness: str, index: int, entry: object, warnings: list[str]) -> HimSurface:
    """Parse one surface in the hub's v2 shape (ownership + discovery)."""
    if not isinstance(entry, dict):
        raise HIMUnavailableError(f"harness {harness!r} surface #{index} must be an object")
    what = f"{harness}.surfaces[{index}]"
    kind = _require_str(entry.get("kind"), f"{what}.kind")
    path = _require_str(entry.get("path"), f"{what}.path")
    _check_path_safety(path, what)

    raw_ownership = entry.get("ownership")
    managed_by: str | None = None
    ownership_note: str | None = None
    if raw_ownership is not None:
        if not isinstance(raw_ownership, dict):
            raise HIMUnavailableError(f"matrix field {what}.ownership must be an object")
        raw_managed = raw_ownership.get("managed_by")
        if raw_managed is not None:
            if not isinstance(raw_managed, str) or not raw_managed:
                raise HIMUnavailableError(
                    f"matrix field {what}.ownership.managed_by must be a string"
                )
            if raw_managed not in MANAGED_BY:
                warnings.append(f"{what}: unknown managed_by {raw_managed!r} — reported verbatim")
            managed_by = raw_managed
        raw_note = raw_ownership.get("note")
        if raw_note is not None and (not isinstance(raw_note, str)):
            raise HIMUnavailableError(f"matrix field {what}.ownership.note must be a string")
        ownership_note = raw_note

    discovery: list[HimDiscovery] = []
    raw_discovery = entry.get("discovery")
    if raw_discovery is not None:
        if not isinstance(raw_discovery, list):
            raise HIMUnavailableError(f"matrix field {what}.discovery must be a list")
        for d_index, d_entry in enumerate(raw_discovery):
            if not isinstance(d_entry, dict):
                raise HIMUnavailableError(
                    f"matrix field {what}.discovery[{d_index}] must be an object"
                )
            reader_face = _require_str(
                d_entry.get("reader_face"), f"{what}.discovery[{d_index}].reader_face"
            )
            owner_face = _opt_str(
                d_entry.get("owner_face"), f"{what}.discovery[{d_index}].owner_face"
            )
            d_what = f"{what}.discovery[{d_index}]"
            raw_prec = d_entry.get("precedence")
            if raw_prec is not None and (
                isinstance(raw_prec, bool) or not isinstance(raw_prec, int)
            ):
                raise HIMUnavailableError(
                    f"matrix field {d_what}.precedence must be an integer when present"
                )
            discovery.append(
                HimDiscovery(reader_face=reader_face, owner_face=owner_face, precedence=raw_prec)
            )

    raw_version_source = entry.get("version_source")
    version_source: str | None
    if raw_version_source is None:
        version_source = None
    elif isinstance(raw_version_source, str):
        version_source = raw_version_source or None
    elif isinstance(raw_version_source, dict):
        # Hub v2 shape: a typed descriptor like {"kind": "none"} — record
        # its kind token, ignore the rest (forward-tolerant).
        raw_kind = raw_version_source.get("kind")
        version_source = raw_kind if isinstance(raw_kind, str) and raw_kind else None
        if version_source is None:
            warnings.append(f"{what}: version_source object without a 'kind' — ignored")
    else:
        raise HIMUnavailableError(
            f"matrix field {what}.version_source must be a string or an object"
        )

    raw_mutability = entry.get("mutability")
    if raw_mutability is not None:
        if not isinstance(raw_mutability, str) or not raw_mutability:
            raise HIMUnavailableError(
                f"matrix field {what}.mutability must be a string when present"
            )
        if raw_mutability not in MUTABILITY:
            warnings.append(f"{what}: unknown mutability {raw_mutability!r} — reported verbatim")

    return HimSurface(
        kind=kind,
        path=path,
        scope=_opt_str(entry.get("scope"), f"{what}.scope"),
        state_class=_parse_state_class(entry.get("state_class"), f"{what}.state_class", warnings),
        mutability=raw_mutability if isinstance(raw_mutability, str) else None,
        managed_by=managed_by,
        ownership_note=ownership_note,
        discovery=tuple(discovery),
        version_source=version_source,
        tool_naming=_opt_str(entry.get("tool_naming"), f"{what}.tool_naming"),
    )


def _parse_harnesses(value: object, warnings: list[str]) -> list[HimHarness]:
    """Parse the ``harnesses`` section (object- or list-form accepted)."""
    if isinstance(value, dict):
        items: list[tuple[str, object]] = list(value.items())
    elif isinstance(value, list):
        items = []
        for entry in value:
            if not isinstance(entry, dict):
                raise HIMUnavailableError("harnesses list entries must be objects")
            name = entry.get("name")
            if not isinstance(name, str) or not name:
                raise HIMUnavailableError("harnesses list entries must carry a 'name' string")
            items.append((name, entry))
    else:
        raise HIMUnavailableError("matrix 'harnesses' must be an object or a list")

    harnesses: list[HimHarness] = []
    for name, entry in items:
        if not isinstance(entry, dict):
            raise HIMUnavailableError(f"harness {name!r} must be an object")
        source: HimSource | None = None
        raw_source = entry.get("source")
        if raw_source is not None:
            if not isinstance(raw_source, dict):
                raise HIMUnavailableError(f"harness {name!r} source must be an object")
            verified = raw_source.get("verified") or raw_source.get("checked")
            if not isinstance(verified, str) or not verified:
                raise HIMUnavailableError(
                    f"harness {name!r} source needs a non-empty 'verified' date"
                )
            source = HimSource(
                url=_require_str(raw_source.get("url"), f"{name}.source.url"),
                verified=verified,
            )
        raw_revision = entry.get("revision")
        if raw_revision is not None and not isinstance(raw_revision, str):
            raise HIMUnavailableError(f"harness {name!r} revision must be a string")
        surfaces_value = entry.get("surfaces")
        surfaces: list[HimSurface] = []
        if surfaces_value is not None:
            if not isinstance(surfaces_value, list):
                raise HIMUnavailableError(f"harness {name!r} surfaces must be a list")
            surfaces = [
                _parse_surface(name, index, entry_surface, warnings)
                for index, entry_surface in enumerate(surfaces_value)
            ]
        harnesses.append(
            HimHarness(name=name, revision=raw_revision, source=source, surfaces=tuple(surfaces))
        )
    return harnesses


def load_him_matrix(pack_root: Path | None = None) -> HimMatrix:
    """Load, validate and guard the vendored matrix; raise on any refusal.

    :param pack_root: explicit pack directory holding ``him.json``
        (tests / callers with a resolved pack root); ``None`` resolves
        via :func:`resolve_him_matrix` across install layouts.
    :raises HIMUnavailableError: matrix absent, unreadable, not JSON or
        structurally invalid.
    :raises HIMSchemaGuardError: schema_version missing/non-integer or
        anything but :data:`KNOWN_SCHEMA_MAJOR`.
    """
    path = resolve_him_matrix(pack_root)
    if path is None:
        raise HIMUnavailableError(
            "him matrix not vendored — expected integrations/him.json "
            "(hub pin pending; no runtime fetch by design)"
        )
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise HIMUnavailableError(f"him matrix unreadable ({path}): {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HIMUnavailableError(f"him matrix is not valid JSON ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise HIMUnavailableError("him matrix root must be a JSON object")

    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise HIMSchemaGuardError(f"matrix schema_version missing or not an integer: {version!r}")
    if version != KNOWN_SCHEMA_MAJOR:
        raise HIMSchemaGuardError(
            f"matrix schema v{version} unsupported (reader knows v{KNOWN_SCHEMA_MAJOR}) — "
            "HIM features refuse (fail-closed); installation is unaffected"
        )

    warnings: list[str] = []
    harnesses = _parse_harnesses(data.get("harnesses"), warnings)
    return HimMatrix(schema_version=version, harnesses=tuple(harnesses), warnings=tuple(warnings))
