"""Instance registry (ADR-0049 wave 0 skeleton).

The machine-readable reference of vesma instances on this machine. ONE
instance = (store home, endpoint) — the registry records one row per
installed profile so the doctor and the CLI can answer "what instances
exist here" without parsing units (the advisory contract: the registry
is REFERENCE data — the units and configs stay the source of truth; a
drifted registry degrades diagnoses, never behavior).

Format: JSON at ``$XDG_STATE_HOME/vesma/instances.json`` — the decision
the wave-0 contract delegated to the executor (§6.2): stdlib-only, strict
types, no YAML boolean-coercion class, stable ``sort_keys`` serialization.
The location is generation-independent and outside every store home tree
(same reasoning as the writer-lock files: a v2 home root IS a store home;
a control-plane reference must not ride the mover's cargo or the C6
digest).

Advisory status, per contract: ``install``/``update`` WRITE,
``doctor``/CLI READ. A write failure is a reported problem line — the
install itself never fails because the registry could not be updated; a
read failure yields an empty registry plus the problem for the reader to
surface. Since wave 1 (ADR-0049 Lock 3) the writers mint the instance id
and record it (the wave-0 ``None`` placeholder; an unmintable identity
degrades advisorially to ``None`` + the problem line).

ADR-0058 (Now-P0c) extends the SAME files ADDITIVELY with a scoped
claim layer (``claims`` array next to the wave-0 ``instances`` array;
``version`` stays 1 — additions only, no reshaping, no narrowing):

- claims are recorded in the registry of the claim's OWN privilege
  scope — user installer → the user registry, root installer → the
  system registry (:func:`system_registry_path`). Across the privilege
  boundary a registry is ADVISORY: readable as reference, never
  authority, never writable by the other side;
- the judge for a claim collision is a LIVE probe (TCP connect +
  ``GET /health`` → ``X-Vesma-Instance-Id``, reusing
  ``vesma.service.instance``), not the file — see
  :func:`find_conflicts`. A confirmed live holder is the loud-refusal
  class; silence is the stale-claim class (warning + sanitize, never a
  refusal). Worst case of a hostile injection into the user-writable
  registry is SELF-DoS of a user-scope install — there is no
  privilege-escalation path through this file.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import socket
import tempfile
from collections.abc import Iterable
from dataclasses import field
from datetime import UTC, datetime
from pathlib import Path

REGISTRY_VERSION = 1
REGISTRY_FILE_NAME = "instances.json"


@dataclasses.dataclass(frozen=True)
class InstanceEntry:
    """One installed instance row (JSON-shaped, wave-0 field set).

    ``ports`` (ADR-0058 Now-P0c): the installer-stamped external-port
    inventory, so claim-vs-claim port conflicts are detectable across
    profiles. Absent in wave-0 rows — parsed as ``()``.
    """

    profile: str  # "user" | "system"
    home: str  # absolute store-home path
    endpoint: str | None  # the API base URL, when known
    unit: str | None  # the systemd unit file name, when known
    instance_id: str | None  # wave 1 mints it; None at wave 0
    updated_at: str  # ISO-8601
    ports: tuple[int, ...] = ()  # ADR-0058: the stamped port inventory


def to_json_mapping(entry: InstanceEntry) -> dict[str, object]:
    """The JSON object shape of one entry (pinned by tests)."""
    return dataclasses.asdict(entry)


def from_json_mapping(raw: object, *, problems: list[str] | None = None) -> InstanceEntry | None:
    """Parse one row; ``None`` on any shape drift (a corrupt row must not
    poison the whole registry read).

    Ports discipline (fix wave, ADR-0058 §3): the WAVE-0 parser is
    LENIENT — an invalid port value (non-int, out of range) is dropped
    and the rest of the row survives, but the drop is never silent:
    callers passing ``problems`` receive one
    ``row <home>: dropped N invalid port value(s)`` line per row
    (:func:`load_claims` feeds it into :attr:`ClaimsState.problems`).
    Duplicate ports merely deduplicate (a duplicate is not corruption).
    The claims parser (:func:`_claim_from_json`) is STRICT by contrast —
    one bad port makes the whole row unparsable; the two disciplines
    are documented on purpose (wave-0 rows are legacy reference data,
    claims are the collision guard)."""
    if not isinstance(raw, dict):
        return None
    profile = raw.get("profile")
    home = raw.get("home")
    if not isinstance(profile, str) or not profile or not isinstance(home, str) or not home:
        return None
    endpoint = raw.get("endpoint")
    unit = raw.get("unit")
    instance_id = raw.get("instance_id")
    updated_at = raw.get("updated_at")
    ports_raw = raw.get("ports")
    ports: list[int] = []
    dropped = 0
    if isinstance(ports_raw, (list, tuple)):
        for port in ports_raw:
            if type(port) is not int or not 0 < port <= 65535 or port in ports:
                if type(port) is not int or not 0 < port <= 65535:
                    dropped += 1
                continue
            ports.append(port)
    if dropped and problems is not None:
        problems.append(
            f"row {home}: dropped {dropped} invalid port value(s) "
            f"({profile} profile — the rest of the row survives)"
        )
    return InstanceEntry(
        profile=profile,
        home=home,
        endpoint=endpoint if isinstance(endpoint, str) else None,
        unit=unit if isinstance(unit, str) else None,
        instance_id=instance_id if isinstance(instance_id, str) else None,
        updated_at=updated_at if isinstance(updated_at, str) else "",
        ports=tuple(sorted(ports)),
    )


@dataclasses.dataclass(frozen=True)
class RegistryState:
    """What a reader gets: the rows plus an advisory problem line (a
    corrupt/unreadable registry is never silent — and never fatal)."""

    entries: tuple[InstanceEntry, ...]
    problem: str | None = None


def registry_path() -> Path:
    """``$XDG_STATE_HOME/vesma/instances.json`` (unset AND empty variable
    both mean the XDG default)."""
    xdg = os.environ.get("XDG_STATE_HOME", "")
    root = Path(xdg) if xdg.strip() else Path.home() / ".local" / "state"
    return root / "vesma" / REGISTRY_FILE_NAME


def load_registry() -> RegistryState:
    """Read the registry; missing file = empty state, corrupt file = empty
    state + the problem line (advisory contract — readers surface it).

    Ports contract (fix round 2, Quality F-4 — documented on purpose):
    ON THIS PATH THE PORTS ARE NOT CONSUMED. The wave-0 parser is lenient
    (an invalid port value is dropped, the row survives), and the
    dropped-port note channel is wired only where a consumer actually
    reads it: :func:`load_claims` passes the problems list, so the
    collision/display path reports every drop. This reader serves
    file-level reference views (DR-30's duplicate-id scan and the like)
    where ports are irrelevant; its single problem slot is reserved for
    file-level drift (unreadable file, unparsable row, scope drift) —
    threading per-row port notes here would bury those signals. A
    consumer that needs the drops reads through :func:`load_claims` (or
    passes its own ``problems`` list to :func:`from_json_mapping`)."""
    path = registry_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return RegistryState(entries=())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return RegistryState(
            entries=(),
            problem=f"instance registry unreadable ({path}): {type(exc).__name__}",
        )
    if not isinstance(raw, dict) or not isinstance(raw.get("instances"), list):
        return RegistryState(
            entries=(),
            problem=f"instance registry has an unexpected shape ({path})",
        )
    entries: list[InstanceEntry] = []
    drifted: list[InstanceEntry] = []
    for row in raw["instances"]:
        entry = from_json_mapping(row)
        if entry is None:
            return RegistryState(
                entries=(),
                problem=f"instance registry carries an unparsable row ({path})",
            )
        if entry.profile == "system":
            # Fix wave (ADR-0058 §3): a system-profile row in the USER
            # registry is the pre-fix writers' legacy — system rows are
            # written to (and read from) the system registry now. Honest
            # drift: the rows stay readable, the problem line says so.
            drifted.append(entry)
        entries.append(entry)
    if drifted:
        homes = ", ".join(entry.home for entry in drifted)
        return RegistryState(
            entries=tuple(entries),
            problem=(
                f"instance registry drift: {len(drifted)} system-profile row(s) sit "
                f"in the user registry ({path}): {homes} — system rows belong in "
                f"{system_registry_path()}"
            ),
        )
    return RegistryState(entries=tuple(entries))


def record_instance(entry: InstanceEntry) -> str | None:
    """Upsert one row in the registry matching the row's own PROFILE
    scope (fix wave, ADR-0058 §3: a ``system`` row belongs in the system
    registry, a ``user`` row in the user one — never in the invoking
    process's home file). Keyed by profile+home; ``None`` on success,
    else the advisory problem line. Atomic: tmp + replace, scoped modes."""
    return _record_instance_in(_scope_registry_path(entry.profile), entry, scope=entry.profile)


def _record_instance_in(path: Path, entry: InstanceEntry, *, scope: str) -> str | None:
    """The scoped upsert body: load the scope's doc, replace the
    (profile, home) row in its ``instances`` array, write back through
    the doc writer (the claims array and every other key ride along
    untouched). Mirrors the wave-0 half-read rule: a registry that was
    only half-read AND still carries rows is never overwritten."""
    doc, problem = _read_claim_doc(path)
    if problem is not None and doc.get("instances"):
        return problem  # never overwrite a registry we only half-read
    entries_raw = doc.get("instances")
    rows = [
        row
        for row in (entries_raw if isinstance(entries_raw, list) else [])
        if not (
            isinstance(row, dict)
            and row.get("profile") == entry.profile
            and row.get("home") == entry.home
        )
    ]
    rows.append(to_json_mapping(entry))
    doc["instances"] = sorted(rows, key=lambda row: (str(row.get("profile")), str(row.get("home"))))
    file_mode, parent_mode = _scope_modes(scope)
    return _write_doc(path, doc, file_mode=file_mode, parent_mode=parent_mode)


def forget_instance(*, profile: str, home: str) -> str | None:
    """Drop the row for (profile, home) — in the registry of the row's
    OWN profile scope (fix wave; see :func:`record_instance`). ``None``
    when done (including "was already absent")."""
    path = _scope_registry_path(profile)
    doc, problem = _read_claim_doc(path)
    if problem is not None and doc.get("instances"):
        return problem
    entries_raw = doc.get("instances")
    rows = [
        row
        for row in (entries_raw if isinstance(entries_raw, list) else [])
        if not (isinstance(row, dict) and row.get("profile") == profile and row.get("home") == home)
    ]
    if isinstance(entries_raw, list) and len(rows) == len(entries_raw):
        return None  # already absent
    doc["instances"] = rows
    file_mode, parent_mode = _scope_modes(profile)
    return _write_doc(path, doc, file_mode=file_mode, parent_mode=parent_mode)


def _key(entry: InstanceEntry) -> tuple[str, str]:
    return (entry.profile, entry.home)


def record_user_profile_instance(unit_name: str, ports: tuple[int, ...] = ()) -> str | None:
    """Writer for the USER profile installs: resolves the current
    settings leniently (defaults, no config-file demand), mints/loads the
    instance id (ADR-0049 Lock 3, wave 1 — the wave-0 ``None`` placeholder
    is filled from here on) and upserts the row. Advisory — callers print
    the problem, never raise. ``ports`` (ADR-0058 Now-P0c): the installer
    publishes the stamped external-port inventory into the row so
    claim-vs-claim port conflicts are detectable across profiles."""
    from vesma.config import Settings
    from vesma.service.instance import (
        InstanceError,
        ensure_instance_id,
        resolve_requested_instance_id,
    )

    settings = Settings()
    settings.resolve_paths()
    mint_problem: str | None = None
    try:
        instance_id = ensure_instance_id(
            settings.vesma.data_dir, env_value=resolve_requested_instance_id()
        )
    except (InstanceError, OSError) as exc:
        # Advisory: an unmintable identity still installs — the row
        # carries instance_id=(None, ports) and the problem line explains it.
        instance_id, mint_problem = None, f"user instance-id mint failed: {exc}"
    problem = record_instance(
        InstanceEntry(
            profile="user",
            home=str(settings.vesma.data_dir),
            endpoint=f"http://{settings.api.host}:{settings.api.port}",
            unit=unit_name,
            instance_id=instance_id,
            updated_at=datetime.now(UTC).isoformat(timespec="seconds"),
            ports=tuple(sorted(set(ports))),
        )
    )
    if mint_problem is not None:
        problem = f"{problem}; {mint_problem}" if problem else mint_problem
    return problem


def mint_system_instance_id(system_home: Path) -> tuple[str | None, str | None]:
    """The SYSTEM home's instance id + an advisory note (or ``None``).

    The id file is minted by the ROOT installer but must stay readable —
    and re-writable at a later boot — by the SERVICE account: ``0644`` +
    account ownership when the account resolves (the id is an identifier,
    never a secret). ``InstanceHomeMismatchError`` cannot happen here (no
    env claim at a system install); any other failure degrades
    advisorially to ``(None, problem)``.

    This is the PUBLIC cross-module mint (fix round 2, Quality F-2 — the
    ``identify_http_holder`` discipline from fix wave 1: a private name
    is never called across modules). The system installer calls THIS;
    the private ``_mint_system_instance_id`` below stays as the
    intra-module delegate."""
    import grp
    import pwd

    from vesma.service.instance import InstanceError, ensure_instance_id, id_file_path
    from vesma.service.unitgen import SYSTEM_GROUP, SYSTEM_USER

    try:
        instance_id = ensure_instance_id(system_home)
    except (InstanceError, OSError) as exc:
        return None, f"system instance-id mint failed ({system_home}): {exc}"
    path = id_file_path(system_home)
    note: str | None = None
    try:
        os.chmod(path, 0o644)
        uid = pwd.getpwnam(SYSTEM_USER).pw_uid
        gid = grp.getgrnam(SYSTEM_GROUP).gr_gid
        os.chown(path, uid, gid)
    except (OSError, KeyError) as exc:
        note = (
            f"system instance-id file left installer-owned ({path}): {exc} — "
            f"the {SYSTEM_USER} account may not be able to rewrite it at boot"
        )
    return instance_id, note


def _mint_system_instance_id(system_home: Path) -> tuple[str | None, str | None]:
    """The private two-arg-era name — a thin delegate to
    :func:`mint_system_instance_id` (kept for the intra-module caller and
    the historical test seam; never called cross-module — pinned by
    tests)."""
    return mint_system_instance_id(system_home)


def record_system_profile_instance(unit_name: str, ports: tuple[int, ...] = ()) -> str | None:
    """Writer for the SYSTEM profile installs (the FHS data root is the
    home); wave 1 fills ``instance_id`` (ADR-0049 Lock 3). Advisory —
    callers print the problem, never raise. ``ports`` (ADR-0058 Now-P0c):
    the stamped external-port inventory rides into the row (claim view)."""
    from vesma.service import fhs

    system_home = fhs.system_data_root()
    instance_id, mint_note = _mint_system_instance_id(system_home)
    problem = record_instance(
        InstanceEntry(
            profile="system",
            home=str(system_home),
            endpoint=None,
            unit=unit_name,
            instance_id=instance_id,
            updated_at=datetime.now(UTC).isoformat(timespec="seconds"),
            ports=tuple(sorted(set(ports))),
        )
    )
    if mint_note is not None:
        problem = f"{problem}; {mint_note}" if problem else mint_note
    return problem


def forget_profile_instance(*, profile: str) -> str | None:
    """Wave-0 writer for whole-profile uninstalls: drop the profile's
    rows — the wave-0 ``instances`` row AND the §3 claim rows keyed by
    that profile — from EVERY scope registry they sit in (advisory per
    file: a registry this caller cannot write contributes its problem
    line; the claim rows it leaves behind self-sanitize through the
    judge). Removal is BY PROFILE on purpose — the uninstall must not
    depend on the CURRENT settings (the row records the home as it was
    installed; a since-drifted config must not orphan it)."""
    problems: list[str] = []
    for scope in CLAIM_SCOPES:
        path = _scope_registry_path(scope)
        doc, problem = _read_claim_doc(path)
        if problem is not None:
            problems.append(problem)
            continue
        changed = False
        entries_raw = doc.get("instances")
        if isinstance(entries_raw, list):
            rows = [
                row
                for row in entries_raw
                if not (isinstance(row, dict) and row.get("profile") == profile)
            ]
            if len(rows) != len(entries_raw):
                doc["instances"] = rows
                changed = True
        claims_raw = doc.get(CLAIMS_KEY)
        if isinstance(claims_raw, list):
            rows = [
                row
                for row in claims_raw
                if not (isinstance(row, dict) and row.get("profile") == profile)
            ]
            if len(rows) != len(claims_raw):
                doc[CLAIMS_KEY] = rows
                changed = True
        if not changed:
            continue
        file_mode, parent_mode = _scope_modes(scope)
        problem = _write_doc(path, doc, file_mode=file_mode, parent_mode=parent_mode)
        if problem is not None:
            problems.append(problem)
    return "; ".join(problems) or None


# ── ADR-0058 (Now-P0c): scoped claims + the live-probe judge ──────────

#: The additive top-level array inside a v1 registry doc (next to the
#: wave-0 ``instances`` array; ``version`` stays 1 — additions only).
CLAIMS_KEY = "claims"

#: The judge's sanitizer mark on a claim row (JSON-only extra key — the
#: :class:`InstanceClaim` contract surface stays fixed).
STALE_KEY = "stale"

#: The shared probe budget of a diagnostic sweep (``status --all``):
#: at most this many TCP connects + identity probes per run, each
#: bounded by its own timeout — a machine with hundreds of recorded
#: claims degrades HONESTLY (unprobed endpoints named) instead of
#: hanging the diagnostic or pretending silence (fix wave, ADR-0058 §6).
DEFAULT_PROBE_BUDGET = 50


@dataclasses.dataclass
class ProbeBudget:
    """A shared, spend-once probe budget (ADR-0058 §6). Every TCP
    connect or identity HTTP probe spends one unit;
    :meth:`try_spend` answers ``False`` once exhausted. Mutable by
    design — the budget is passed BY REFERENCE through a whole sweep."""

    max_probes: int = DEFAULT_PROBE_BUDGET
    remaining: int = field(default=-1)

    def __post_init__(self) -> None:
        # ``remaining`` follows ``max_probes`` unless set explicitly
        # (``-1`` = unset; a dataclass default of DEFAULT_PROBE_BUDGET
        # would capture the import-time value and desynchronize a
        # runtime-lowered max).
        if self.remaining < 0:
            self.remaining = self.max_probes

    def try_spend(self) -> bool:
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        return True


#: The maximum number of ports one claim row may carry (fix wave,
#: ADR-0058 §3 probe budget): more than this makes the row UNPARSABLE
#: (strict claims discipline — a bloated row is either corrupt or
#: hostile, and the judge must not dial 500 endpoints for it). The
#: inventory the installer stamps is 3 ports; 16 is the generous ceiling.
MAX_CLAIM_PORTS = 16

#: The privilege scopes a claim can live in. ``user`` → the user
#: registry (:func:`user_registry_path`); ``system`` → the system
#: registry (:func:`system_registry_path`).
CLAIM_SCOPES: tuple[str, ...] = ("user", "system")

#: The loopback address every claim probe dials. Claims record PORTS,
#: not bind addresses; a listener bound strictly to a non-loopback
#: interface is invisible to the probe (accepted advisory limitation).
PROBE_HOST = "127.0.0.1"

logger = logging.getLogger("vesma.service.instance_registry")


class RegistryClaimError(RuntimeError):
    """A claim could not be recorded — fail-loud (ADR-0058 §3).

    ``claim()`` has no return channel (``-> None``, the wave contract):
    a claim that silently vanished would silently disable every
    collision check built on top of it. Callers wanting the advisory
    behavior catch this and print; the install path must not.
    """


@dataclasses.dataclass(frozen=True)
class InstanceClaim:
    """One scoped claim row (ADR-0058 §3 — the installer contract).

    ``scope`` names the privilege level the claim is RECORDED in
    (``'system' | 'user'`` — it decides the file and the write
    privilege); ``profile`` names the install kind. They coincide for
    vesma's own flows; the fields stay distinct because only the scope
    crosses the privilege boundary.
    """

    instance_id: str
    profile: str
    home: str
    ports: tuple[int, ...]
    unit: str
    scope: str  # 'system' | 'user'
    updated_at: str


@dataclasses.dataclass(frozen=True)
class Conflict:
    """One port-intersecting claim + the judge's live-probe evidence.

    ``live_holder_id`` is set iff one of the claim's ports ANSWERED the
    identity probe — a confirmed live vesma holder, the loud-refusal
    class. ``None`` + empty ``listening_ports`` = total silence (the
    stale-claim class). ``None`` + non-empty ``listening_ports`` = the
    port is held by a process that does not identify itself — treat it
    as OCCUPIED, never stale (serve-time preflight re-refuses with its
    own typed error anyway). ``listening_ports`` rides AFTER the two
    verbatim contract fields, defaulted, so positional construction
    with ``claim`` + ``live_holder_id`` keeps working.
    """

    claim: InstanceClaim
    live_holder_id: str | None
    listening_ports: tuple[int, ...] = ()


@dataclasses.dataclass(frozen=True)
class ClaimsState:
    """The merged claims read (the advisory contract, claims edition).

    ``claims`` — rows not marked stale; ``stale_claims`` — rows the
    judge has marked (``stale: true`` in JSON); ``problems`` — the
    advisory problem lines (an unreadable scope registry contributes
    its problem and no rows, never an exception)."""

    claims: tuple[InstanceClaim, ...] = ()
    stale_claims: tuple[InstanceClaim, ...] = ()
    problems: tuple[str, ...] = ()


def user_registry_path() -> Path:
    """The USER scope registry — the wave-0 file, same path."""
    return registry_path()


def system_registry_path(prefix: Path | None = None) -> Path:
    """The SYSTEM scope registry: ``/var/lib/vesma/instances.json``.

    The system registry rides the install-state directory (ADR-0058 §3):
    the FHS manifest has no state-DIRECTORY role (only the
    ``install_state`` FILE role), so the path derives from the manifest
    with no independent path math, and ``prefix`` keeps the dest-dir
    technique testable. Discovery nuance: the manifest holds ``data_root``
    at ``0750 vesma:vesma``, so the full merged picture is readable by root
    and by the vesma service account; a plain-login process gets the
    advisory problem line and its user-scope rows (``sudo vesma service
    status --all`` sees the whole machine — the diagnosis command).
    """
    from vesma.service import fhs

    return fhs.system_install_state_path(prefix).parent / REGISTRY_FILE_NAME


def _scope_registry_path(scope: str) -> Path:
    if scope == "user":
        return user_registry_path()
    if scope == "system":
        return system_registry_path()
    raise RegistryClaimError(
        f"unknown claim scope {scope!r} — expected one of {list(CLAIM_SCOPES)}"
    )


def _scope_modes(scope: str) -> tuple[int, int]:
    """``(file_mode, parent_dir_mode)`` per scope. User: 0600/0700 (the
    wave-0 contract). System: 0644/0750 — the file stays readable by
    anything that may traverse the FHS data root, and the registry
    writer never WIDENS the manifest's ``data_root`` mode."""
    if scope == "system":
        return 0o644, 0o750
    return 0o600, 0o700


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _read_claim_doc(path: Path) -> tuple[dict[str, object], str | None]:
    """The raw registry doc, or the canonical skeleton + no problem when
    the file is missing (a claims-first writer must still produce a
    valid v1 doc: ``version`` + ``instances`` + its ``claims`` array).
    Any other unreadable/shape-drifted file degrades to an empty doc +
    the problem line (the wave-0 advisory contract)."""
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": REGISTRY_VERSION, "instances": []}, None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {}, f"instance registry unreadable ({path}): {type(exc).__name__}"
    if not isinstance(raw, dict) or not isinstance(raw.get("instances"), list):
        return {}, f"instance registry has an unexpected shape ({path})"
    return raw, None


def _claim_from_json(raw: object) -> InstanceClaim | None:
    """Parse one claim row; ``None`` on any shape drift (a corrupt row
    must not poison the whole read — the wave-0 rule)."""
    if not isinstance(raw, dict):
        return None
    instance_id = raw.get("instance_id")
    profile = raw.get("profile")
    home = raw.get("home")
    unit = raw.get("unit")
    scope = raw.get("scope")
    updated_at = raw.get("updated_at")
    ports_raw = raw.get("ports")
    if (
        not isinstance(instance_id, str)
        or not instance_id
        or not isinstance(profile, str)
        or not profile
        or not isinstance(home, str)
        or not home
        or not isinstance(unit, str)
        or not unit
        or not isinstance(scope, str)
        or scope not in CLAIM_SCOPES
        or not isinstance(ports_raw, list)
        or len(ports_raw) > MAX_CLAIM_PORTS  # the probe-budget ceiling (fix wave)
    ):
        return None
    ports: list[int] = []
    for port in ports_raw:
        # ``type(...) is int``: bool is an int subclass — a JSON true
        # must never become port 1.
        if type(port) is not int or not 0 < port <= 65535 or port in ports:
            return None
        ports.append(port)
    return InstanceClaim(
        instance_id=instance_id,
        profile=profile,
        home=home,
        ports=tuple(sorted(ports)),
        unit=unit,
        scope=scope,
        updated_at=updated_at if isinstance(updated_at, str) else "",
    )


def _claim_to_json(claim_row: InstanceClaim, *, stale: bool) -> dict[str, object]:
    row: dict[str, object] = {
        "instance_id": claim_row.instance_id,
        "profile": claim_row.profile,
        "home": claim_row.home,
        "ports": sorted(set(claim_row.ports)),
        "unit": claim_row.unit,
        "scope": claim_row.scope,
        "updated_at": claim_row.updated_at,
    }
    if stale:
        row[STALE_KEY] = True
    return row


def _claim_from_entry(entry: InstanceEntry) -> InstanceClaim:
    """Wave-0 row → claim view: ports unknown (``()``), identity not yet
    minted (``""``). The row's profile doubles as the scope — wave-0
    rows live in the file their writer targeted and never cross the
    privilege boundary."""
    return InstanceClaim(
        instance_id=entry.instance_id or "",
        profile=entry.profile,
        home=entry.home,
        ports=(),
        unit=entry.unit or "",
        scope=entry.profile,
        updated_at=entry.updated_at,
    )


def _ordered(source: dict[tuple[str, str], InstanceClaim]) -> tuple[InstanceClaim, ...]:
    """Stable (scope, home) ordering for the merged claim views."""
    return tuple(source[key] for key in sorted(source))


def load_claims() -> ClaimsState:
    """Merge the discoverable registries (user, then system) into
    claims. Per file: wave-0 ``instances`` rows surface as derived
    claims and explicit ``claims`` rows override the derived view of
    the same (scope, home); the system file is read LAST so an explicit
    system claim wins over a same-key derived row. A scope registry
    that is missing contributes nothing (normal); an unreadable one
    contributes its problem line and no rows (advisory).

    Scope follows the FILE OF ORIGIN (fix wave, ADR-0058 §3): a row
    sitting in a scope's registry is that scope's row — a row whose
    embedded scope field names the OTHER scope (or a wave-0 row whose
    profile does) is honest drift: a problem line, and never a claim.
    The writers (:func:`claim`, :func:`record_instance`) always place a
    row in its own scope's file; the field check is the read-side
    defense against hand edits and legacy rows."""
    live: dict[tuple[str, str], InstanceClaim] = {}
    stale: dict[tuple[str, str], InstanceClaim] = {}
    problems: list[str] = []
    for scope, path in (("user", user_registry_path()), ("system", system_registry_path())):
        doc, problem = _read_claim_doc(path)
        if problem is not None:
            problems.append(problem)
            continue
        entries_raw = doc.get("instances")
        if isinstance(entries_raw, list):
            for entry_raw in entries_raw:
                entry = from_json_mapping(entry_raw, problems=problems)
                if entry is None:
                    continue  # load_registry already reports this drift
                if entry.profile != scope:
                    # Fix wave (ADR-0058 §3): the row's PROFILE decides
                    # the file it belongs in — a row sitting in the other
                    # scope's registry is legacy drift, reported honestly
                    # and NOT turned into a claim (the scope would lie).
                    problems.append(
                        f"instance registry drift: a {entry.profile!r} wave-0 row "
                        f"({entry.home}) sits in the {scope!r} registry ({path}) — "
                        "ignored for claims; scope follows the file of origin"
                    )
                    continue
                live.setdefault((entry.profile, entry.home), _claim_from_entry(entry))
        claims_raw = doc.get(CLAIMS_KEY)
        if isinstance(claims_raw, list):
            for raw in claims_raw:
                parsed = _claim_from_json(raw)
                if parsed is None:
                    problems.append(f"instance registry carries an unparsable claim row ({path})")
                    continue
                if parsed.scope != scope:
                    # Fix wave (ADR-0058 §3): the scope of a claim is the
                    # FILE it lies in — a row carrying the other scope's
                    # field is unparsable, never a displayed claim (the
                    # file-of-origin rule beats the row's self-declared
                    # scope: display-truth over embedded data).
                    problems.append(
                        f"instance registry carries a claim row with a foreign "
                        f"scope field ({parsed.scope!r} row in the {scope!r} "
                        f"registry, {path}) — treated as unparsable"
                    )
                    continue
                target = stale if isinstance(raw, dict) and raw.get(STALE_KEY) else live
                target[parsed.scope, parsed.home] = parsed
    return ClaimsState(
        claims=_ordered(live),
        stale_claims=_ordered(stale),
        problems=tuple(problems),
    )


def iter_claims() -> list[InstanceClaim]:
    """The merged discoverable claims, stale-marked rows included (the
    bare list has no staleness channel and the judge re-probes anyway).
    Read-only across the privilege boundary by construction: the only
    writes go to the claim's OWN scope. Read problems degrade to module
    log warnings here; programmatic readers who need them call
    :func:`load_claims`."""
    state = load_claims()
    for problem in state.problems:
        logger.warning("%s", problem)
    return [*state.claims, *state.stale_claims]


def claim(entry: InstanceClaim) -> None:
    """Record one claim into the registry of the claim's OWN scope
    (ADR-0058 §3: user installer ↔ user registry, root installer ↔
    system registry). Upsert keyed by (scope, home); a fresh claim
    clears any stale mark — the writer owns the row's liveness again.
    An empty ``updated_at`` is stamped now.

    Fail-loud (the ADR-0058 refusal class): a registry that cannot be
    READ raises (never claim over a half-read file) and one that cannot
    be WRITTEN raises :class:`RegistryClaimError` — a silently vanished
    claim would silently disable every collision check on top of it.

    Worst case (ADR-0058 §3): a hostile injection into the user-writable
    registry is SELF-DoS of a user-scope install — the judge refuses on
    a LIVE probe, not on the file; the system registry is not
    user-writable; no privilege-escalation path exists through either.
    """
    path = _scope_registry_path(entry.scope)
    doc, problem = _read_claim_doc(path)
    if problem is not None:
        raise RegistryClaimError(f"{problem} — refusing to claim over a registry we only half-read")
    stale_keys: set[tuple[str, str]] = set()
    keep: list[InstanceClaim] = []
    unparsable: list[object] = []
    claims_raw = doc.get(CLAIMS_KEY)
    if isinstance(claims_raw, list):
        for raw in claims_raw:
            parsed = _claim_from_json(raw)
            if parsed is None:
                # Fix wave (ADR-0058 §3): a row this rewrite cannot parse
                # is KEPT VERBATIM — never laundered out of existence by
                # the upsert — and surfaces as a logged problem line (a
                # silent data loss would read as "the row was never
                # there"). Unparsable rows sort last, after the parsed
                # ones (they carry no usable scope/home keys).
                unparsable.append(raw)
                logger.warning("claim rewrite kept an unparsable row verbatim (%s): %r", path, raw)
                continue
            if (parsed.scope, parsed.home) == (entry.scope, entry.home):
                continue  # replaced by the fresh claim below
            keep.append(parsed)
            if isinstance(raw, dict) and raw.get(STALE_KEY):
                stale_keys.add((parsed.scope, parsed.home))
    fresh = dataclasses.replace(entry, updated_at=entry.updated_at or _now_iso())
    parsed_rows = [
        _claim_to_json(item, stale=(item.scope, item.home) in stale_keys) for item in keep
    ]
    parsed_rows.append(_claim_to_json(fresh, stale=False))
    parsed_rows.sort(key=lambda row: (row["scope"], row["home"]))
    doc[CLAIMS_KEY] = [*parsed_rows, *unparsable]
    file_mode, parent_mode = _scope_modes(entry.scope)
    failure = _write_doc(path, doc, file_mode=file_mode, parent_mode=parent_mode)
    if failure is not None:
        raise RegistryClaimError(failure)


def refresh_claim_instance_id(*, home: str, instance_id: str) -> str | None:
    """Point every row recorded for ``home`` — claim rows AND wave-0
    ``instances`` rows, in whichever scope registry carries them — at
    ``instance_id`` (the ADR-0058 fix-12 half of the migrate loop: after
    the unconditional destination re-mint, a stale row would make
    ``service status --all`` report a «foreign instance-id» for a
    LEGITIMATELY migrated home). Scope, home and ports are untouched —
    only the identity (and ``updated_at``) change.

    ADVISORY by contract: returns the joined problem lines (an
    unreadable registry, a scope file this caller may not write across
    the privilege boundary) or ``None``; a missing row for the home is
    the normal case (a fresh ``--to`` target) and contributes nothing.
    Never raises — the mover's caller surfaces the advisory lines."""
    problems: list[str] = []
    touched = False
    for scope in CLAIM_SCOPES:
        path = _scope_registry_path(scope)
        doc, problem = _read_claim_doc(path)
        if problem is not None:
            problems.append(problem)
            continue
        changed = False
        claims_raw = doc.get(CLAIMS_KEY)
        if isinstance(claims_raw, list):
            for raw in claims_raw:
                if not isinstance(raw, dict) or raw.get("home") != home:
                    continue
                if "instance_id" in raw:
                    raw["instance_id"] = instance_id
                    raw["updated_at"] = _now_iso()
                    changed = True
        entries_raw = doc.get("instances")
        if isinstance(entries_raw, list):
            for raw in entries_raw:
                if not isinstance(raw, dict) or raw.get("home") != home:
                    continue
                raw["instance_id"] = instance_id
                raw["updated_at"] = _now_iso()
                changed = True
        if not changed:
            continue
        touched = True
        file_mode, parent_mode = _scope_modes(scope)
        problem = _write_doc(path, doc, file_mode=file_mode, parent_mode=parent_mode)
        if problem is not None:
            problems.append(problem)
    if not touched and not problems:
        return None  # no row for this home — the fresh-target normal case
    logger.info(
        "claim rows re-pointed after re-identity: home=%s id=%s touched=%s",
        home,
        instance_id,
        touched,
    )
    return "; ".join(problems) or None


def forget_home_rows(*, home: str) -> str | None:
    """Drop EVERY row recorded for ``home`` — claim rows AND wave-0
    ``instances`` rows, in BOTH scope registries (ADR-0058 fix round 2,
    the migrate-source retirement: after a move the SOURCE home's rows
    keep the OLD identity, and ``vesma service status --all`` would
    compare them against the ports the MIGRATED home now serves —
    a false «foreign instance-id» verdict forever). The rows are dropped,
    not re-pointed: the source home still carries its OLD id file (the
    mover never re-identifies the source), so a refresh would make the
    row lie about a home that never got the new identity.

    Matching is realpath-normalized (the recorded spelling may differ
    from the operator's ``--from`` — a trailing slash, ``~``, a symlink
    leg) — the same discipline as the doctor's DR-30 home dedup. Fix
    round 4 (Security F-W4-SEC-1): both historical row spellings match
    when the retirement targets the FLAT root — the plain home AND the
    canonical ``<home>/data`` store dir (a flat pre-2.1 source records
    its rows against the home root, a migrated 6.0 home under
    ``<home>/data``); matching only one spelling leaves the other's rows
    behind after a move.

    Accepted residual (cascade round 5, Design): the matching is
    DIRECTION-dependent and reaches exactly ONE ``/data`` leg below the
    caller's target. A FLAT-root caller reaches the canonical spelling —
    rows recorded at ``<home>/data`` retire; a PATHOLOGICALLY nested
    install two legs below (its own home equals ``<home>/data/data``)
    SURVIVES (advisory-class: registry rows only, never store data; the
    live probe re-judges — pinned). A canonical caller matches canonical
    rows and that same nested spelling (the accepted over-match, also
    pinned) but NEVER matches upward — a row recorded under the parent
    plain home survives (pinned). All three sides live in
    ``tests/test_instance_registry.py`` (TestForgetHomeRows).

    ADVISORY by contract (same as :func:`refresh_claim_instance_id`):
    returns the joined problem lines or ``None``; no row for the home is
    the normal case and contributes nothing. Unparsable neighbor rows
    are kept verbatim (the :func:`claim` rewrite discipline). Never
    raises — the mover's caller surfaces the advisory lines."""
    target = os.path.realpath(home)
    target_data = os.path.realpath(str(Path(home) / "data"))

    def _matches(raw_home: object) -> bool:
        if not isinstance(raw_home, str):
            return False
        if raw_home == home:
            return True
        resolved = os.path.realpath(raw_home)
        return resolved in (target, target_data)

    problems: list[str] = []
    dropped = 0
    for scope in CLAIM_SCOPES:
        path = _scope_registry_path(scope)
        doc, problem = _read_claim_doc(path)
        if problem is not None:
            problems.append(problem)
            continue
        changed = False
        claims_raw = doc.get(CLAIMS_KEY)
        if isinstance(claims_raw, list):
            keep = [
                raw
                for raw in claims_raw
                if not (isinstance(raw, dict) and _matches(raw.get("home")))
            ]
            if len(keep) != len(claims_raw):
                doc[CLAIMS_KEY] = keep
                dropped += len(claims_raw) - len(keep)
                changed = True
        entries_raw = doc.get("instances")
        if isinstance(entries_raw, list):
            keep = [
                raw
                for raw in entries_raw
                if not (isinstance(raw, dict) and _matches(raw.get("home")))
            ]
            if len(keep) != len(entries_raw):
                doc["instances"] = keep
                dropped += len(entries_raw) - len(keep)
                changed = True
        if not changed:
            continue
        file_mode, parent_mode = _scope_modes(scope)
        problem = _write_doc(path, doc, file_mode=file_mode, parent_mode=parent_mode)
        if problem is not None:
            problems.append(problem)
    if dropped:
        logger.info(
            "source-home rows retired after re-identity: home=%s dropped=%s",
            home,
            dropped,
        )
    return "; ".join(problems) or None


def forget_claim(*, scope: str, home: str) -> str | None:
    """Drop one claim row (the claim-keyed counterpart of
    :func:`forget_instance`, for uninstall flows). Advisory: returns the
    problem line instead of raising, ``None`` when done (including
    "was already absent")."""
    path = _scope_registry_path(scope)
    doc, problem = _read_claim_doc(path)
    if problem is not None:
        return problem
    claims_raw = doc.get(CLAIMS_KEY)
    if not isinstance(claims_raw, list):
        return None  # nothing recorded
    keep = [
        raw
        for raw in claims_raw
        if (parsed := _claim_from_json(raw)) is None or (parsed.scope, parsed.home) != (scope, home)
    ]
    if len(keep) == len(claims_raw):
        return None
    doc[CLAIMS_KEY] = keep
    file_mode, parent_mode = _scope_modes(scope)
    return _write_doc(path, doc, file_mode=file_mode, parent_mode=parent_mode)


def _set_claim_stale(claim_row: InstanceClaim, *, stale: bool) -> str | None:
    """Flip the stale mark on one claim row (the judge's sanitizer).
    Advisory hygiene: returns the problem line instead of raising —
    losing the mark degrades the display, never the refusal logic (the
    judge always re-probes)."""
    path = _scope_registry_path(claim_row.scope)
    doc, problem = _read_claim_doc(path)
    if problem is not None:
        return problem
    claims_raw = doc.get(CLAIMS_KEY)
    if not isinstance(claims_raw, list):
        return f"instance registry has no claims array ({path})"
    changed = False
    for raw in claims_raw:
        if not isinstance(raw, dict):
            continue
        parsed = _claim_from_json(raw)
        if parsed is None or (parsed.scope, parsed.home) != (claim_row.scope, claim_row.home):
            continue
        if stale:
            raw[STALE_KEY] = True
        else:
            raw.pop(STALE_KEY, None)
        changed = True
    if not changed:
        return None
    doc[CLAIMS_KEY] = claims_raw
    file_mode, parent_mode = _scope_modes(claim_row.scope)
    return _write_doc(path, doc, file_mode=file_mode, parent_mode=parent_mode)


def port_listening(host: str, port: int, *, timeout_s: float = 1.0) -> bool:
    """The TCP half of the judge: True iff something ACCEPTS on
    (host, port). Port ``<= 0`` (ephemeral — tests) never listens."""
    if port <= 0:
        return False
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(timeout_s)
    try:
        return probe.connect_ex((host, port)) == 0
    finally:
        probe.close()


@dataclasses.dataclass(frozen=True)
class ClaimProbe:
    """The judge's evidence for one claim: who (if anyone) holds it.

    ``unprobed_ports`` (fix wave, ADR-0058 §6): ports whose evidence was
    NOT collected because the caller's shared probe budget ran out —
    additive and defaulted after the two verbatim contract fields +
    ``listening_ports``; a caller that never passes a budget always
    sees ``()``.

    Overlap invariant (fix round 2, Design): a port MAY appear in BOTH
    ``listening_ports`` and ``unprobed_ports``. The two fields answer
    different questions — ``listening_ports`` says "something ACCEPTS
    here" (TCP evidence collected), ``unprobed_ports`` says "the IDENTITY
    evidence is missing" (budget ran out before the ``/health`` probe).
    A listener whose identity probe was budget-starved is legitimately
    in both: treating the fields as disjoint would either lose a known
    listener or hide a missing identity. Renderers of the union MUST
    deduplicate (the ``status --all`` deep sweep — which renders this —
    owns that half of the contract)."""

    claim: InstanceClaim
    live_holder_id: str | None
    listening_ports: tuple[int, ...]
    unprobed_ports: tuple[int, ...] = ()


def probe_claim(
    claim_row: InstanceClaim,
    *,
    host: str = PROBE_HOST,
    budget: ProbeBudget | None = None,
) -> ClaimProbe:
    """The live-probe judge for one claim (ADR-0058 §3): TCP-connect
    each claimed port, then ``GET /health`` → ``X-Vesma-Instance-Id`` —
    reusing ``vesma.service.instance.identify_http_holder`` (the PUBLIC
    identity primitive; its 2.0 s timeout sits under the ADR-0058 §6 3 s
    ceiling). The first identifying port wins; unidentified listeners
    are evidence, never identification.

    ``budget`` (fix wave, ADR-0058 §6): every TCP connect and every
    identity probe SPENDS one unit of the shared :class:`ProbeBudget`;
    once exhausted, the remaining ports (and the identity probes of
    listeners still queued) are NOT probed and ride
    :attr:`ClaimProbe.unprobed_ports` — the caller degrades honestly
    ("budget exhausted, N endpoints unprobed") instead of running
    unbounded or pretending silence. ``budget=None`` (the default) keeps
    the unbounded behavior for single-claim callers."""
    listening: list[int] = []
    unprobed: list[int] = []
    for port in claim_row.ports:
        if port <= 0:
            continue  # ephemeral — never listens, never probes
        if budget is not None and not budget.try_spend():
            unprobed.append(port)
            continue
        if port_listening(host, port):
            listening.append(port)
    holder: str | None = None
    if listening:
        from vesma.service import instance as instance_mod

        for port in listening:
            if budget is not None and not budget.try_spend():
                unprobed.append(port)  # listening — but identity unprobed
                continue
            holder = instance_mod.identify_http_holder(host, port)
            if holder is not None:
                break
    return ClaimProbe(
        claim=claim_row,
        live_holder_id=holder,
        listening_ports=tuple(listening),
        unprobed_ports=tuple(unprobed),
    )


def find_conflicts(
    ports: Iterable[int],
    *,
    scope: str,
    state: ClaimsState | None = None,
) -> list[Conflict]:
    """The claim-collision judge (ADR-0058 §3): every recorded claim
    whose ports intersect ``ports``, with live-probe evidence attached.

    ``state`` (fix round 2, Quality F-5): a pre-loaded merged claims read
    — a caller that already read the registries (the installer judge
    needs the problems channel anyway) passes it here so ONE read serves
    both the problems and the conflicts; ``None`` (the default) reads
    fresh, preserving the standalone behavior.

    Verdicts, per intersection:

    - a port ANSWERS the identity probe → ``Conflict(live_holder_id=…)``
      names the holder — the caller's loud-refusal class;
    - total silence → ``live_holder_id=None``, ``listening_ports=()`` —
      the STALE-CLAIM class: the row is marked stale (sanitized) when it
      lives in the CALLER'S OWN scope registry, warning logged; rows in
      the OTHER scope's registry are read-only across the privilege
      boundary and only warn;
    - a listener that does not identify itself → ``live_holder_id=None``
      with non-empty ``listening_ports`` — OCCUPIED, never stale.

    Both scopes are searched: the 2026-12-17 incident was exactly a
    cross-scope collision (system profile vs user PROD store). ``scope``
    is the CLAIMING side's scope — it decides where sanitization may
    write, not where conflicts are looked for. A stale-marked own-scope
    row that now probes LIVE is un-marked (self-heal). A typo'd scope
    raises :class:`RegistryClaimError` — it must not silently search
    nothing."""
    if scope not in CLAIM_SCOPES:
        raise RegistryClaimError(
            f"unknown conflict scope {scope!r} — expected one of {list(CLAIM_SCOPES)}"
        )
    wanted = {int(p) for p in ports}
    merged = load_claims() if state is None else state
    stale_keys = {(row.scope, row.home) for row in merged.stale_claims}
    conflicts: list[Conflict] = []
    for candidate in (*merged.claims, *merged.stale_claims):
        if not any(p in wanted for p in candidate.ports):
            continue
        evidence = probe_claim(candidate)
        if evidence.live_holder_id is None and not evidence.listening_ports:
            if candidate.scope == scope:
                failure = _set_claim_stale(candidate, stale=True)
                if failure is not None:
                    logger.warning("stale-claim sanitize failed: %s", failure)
                logger.warning(
                    "stale claim sanitized (nothing listens on its ports): %s on %s (%s)",
                    candidate.instance_id or "<unminted>",
                    candidate.home,
                    candidate.scope,
                )
            else:
                logger.warning(
                    "stale claim in the %s registry (read-only across the privilege "
                    "boundary — not sanitized): %s on %s",
                    candidate.scope,
                    candidate.instance_id or "<unminted>",
                    candidate.home,
                )
        elif (
            evidence.live_holder_id is not None
            and candidate.scope == scope
            and (candidate.scope, candidate.home) in stale_keys
        ):
            failure = _set_claim_stale(candidate, stale=False)
            if failure is not None:
                logger.warning("stale-mark clear failed: %s", failure)
        conflicts.append(
            Conflict(
                claim=candidate,
                live_holder_id=evidence.live_holder_id,
                listening_ports=evidence.listening_ports,
            )
        )
    return conflicts


def system_registry_confirms(instance_id: str) -> bool:
    """TRUE iff the SYSTEM registry records a row (claim OR wave-0) whose
    identity is ``instance_id`` in the system scope (ADR-0058 fix round
    2, Security F-2: the self-skip confirmation).

    The security shape: the system registry lives in the 0750 root-owned
    install-state directory and is written only by the root installer —
    a same-uid process can MINT a matching id file (the id file is 0644
    by design: an identifier, never a secret) but CANNOT plant a row
    here. A live holder answering with the system home's id is therefore
    trusted as "the profile itself" only when the root-written file
    corroborates the id; otherwise the holder is treated as FOREIGN.

    Conservative by construction: an absent, unreadable or half-read
    registry NEVER confirms (the self-skip then never fires — the loud
    refusal is the safe side). The USER scope deliberately needs no such
    confirmation: the user registry is same-uid writable, so a claim row
    in it adds nothing a hostile same-uid process could not also write —
    there, the live id match alone stays the rule (documented
    difference, ADR-0058 §3 threat model)."""
    if not instance_id:
        return False
    doc, problem = _read_claim_doc(system_registry_path())
    if problem is not None:
        return False  # half-read / absent — never confirms
    claims_raw = doc.get(CLAIMS_KEY)
    if isinstance(claims_raw, list):
        for raw in claims_raw:
            parsed = _claim_from_json(raw)
            if (
                parsed is not None
                and parsed.scope == "system"
                and parsed.instance_id == instance_id
            ):
                return True
    entries_raw = doc.get("instances")
    if isinstance(entries_raw, list):
        for raw in entries_raw:
            entry = from_json_mapping(raw)
            if entry is not None and entry.profile == "system" and entry.instance_id == instance_id:
                return True
    return False


def judge_install_ports(
    ports: Iterable[int],
    *,
    scope: str,
    own_instance_id: str | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The installer's claim-collision verdict (ADR-0058 §3, fix wave):
    run :func:`find_conflicts` over the profile's full port inventory and
    split the outcome into ``(refusal_lines, registry_problems)``.

    - a conflict whose holder ANSWERED the identity probe is the
      loud-refusal class: the line names the holder id, the claim it
      came from and the ``vesma service status --all`` diagnosis advice.
      The CALLER turns non-empty ``refusal_lines`` into its own typed
      error (``InstallError`` / ``SystemInstallError`` — this module
      stays free of installer error types);
    - a holder that answered with ``own_instance_id`` is the TARGET
      PROFILE ITSELF (an idempotent re-install over the live instance)
      and is skipped — the caller must pass the target home's persisted
      id (its id file) for that skip to exist. ``own_instance_id`` is
      KEYWORD-REQUIRED with no default (fix round 2 QA pin): omitting it
      is a TypeError — a call-site that wants no self-skip passes
      ``None`` EXPLICITLY (no implicit opt-out, the unitgen
      required-kwarg pattern from fix wave 1). SYSTEM scope additionally
      demands corroboration (Security F-2, fix round 2): the skip fires
      only when :func:`system_registry_confirms` finds the id in the
      root-written system registry; without the row the holder is
      treated as FOREIGN — a loud WARN line joins the problems and the
      normal refusal is produced (a same-uid squatter can mint a
      matching id file, never a registry row). The USER scope keeps the
      plain id match — its registry is same-uid writable, a claim row
      there proves nothing extra;
    - the registry read problems (:attr:`ClaimsState.problems`) ride
      verbatim — a half-read registry is never silently judged: with
      refusals present the problems join the refusal text, clean runs
      surface them as report lines. The file is ADVISORY either way (the
      judge is the live probe); problems never block an install alone.

    SIDE EFFECT (fix round 2, Quality F-6 — documented honestly):
    judging WRITES the registries. :func:`find_conflicts` sanitizes its
    own scope's stale claims (marks a silent row stale, clears a stale
    mark when the row probes live again) DURING the verdict — before
    the caller's first install mutation, but not write-free. This is
    advisory registry hygiene (losing the mark degrades the display,
    never the refusal logic), and it never touches the OTHER scope's
    file across the privilege boundary. A caller that must not write at
    all should not run the judge; the installers legitimately may.
    """
    wanted = {int(p) for p in ports}
    # ONE registry read serves both the problems channel and the judge
    # (fix round 2, Quality F-5); the pre-loaded state rides into
    # find_conflicts so the merged view is read exactly once.
    state = load_claims()
    conflicts = find_conflicts(wanted, scope=scope, state=state)
    from vesma.service.instance import is_self_holder

    refusals: list[str] = []
    problems = list(state.problems)
    for conflict in conflicts:
        holder = conflict.live_holder_id
        if holder is None:
            continue
        # the ONE self-holder rule — shared with the live preflight
        if own_instance_id is not None and is_self_holder(holder, own_instance_id):
            if scope == "system" and not system_registry_confirms(own_instance_id):
                # Security F-2 (fix round 2): a SYSTEM-scope self-skip is
                # corroborated by the root-written registry — a same-uid
                # squatter can mint a matching id file (0644 by design)
                # but cannot plant a row in the 0750 registry. No row →
                # NO skip: the loud WARN line rides the report (the
                # refusal path below is the safe side of the doubt).
                intersection = sorted(set(conflict.claim.ports) & wanted)
                problems.append(
                    f"self-skip REFUSED: port(s) {', '.join(str(p) for p in intersection)} "
                    f"answer with this profile's id ({own_instance_id}) but the system "
                    "registry records no claim row for it — treating the holder as "
                    "FOREIGN (a matching id file can be planted by any same-uid "
                    "process; the root-written system registry is the confirmation). "
                    "If this is genuinely this profile's live service, its claim row "
                    "is missing — stop the service and re-install to re-record it"
                )
            else:
                logger.info(
                    "install judge: port holder on %s answers as THIS profile's "
                    "instance (%s) — idempotent re-install, gate passed",
                    sorted(set(conflict.claim.ports) & wanted) or conflict.claim.ports,
                    holder,
                )
                continue
        intersection = sorted(set(conflict.claim.ports) & wanted)
        refusals.append(
            f"port(s) {', '.join(str(p) for p in intersection)}: a LIVE vesma instance "
            f"holds them (id: {holder!r}, claim home: {conflict.claim.home}, "
            f"scope: {conflict.claim.scope}) — refusing to install (ADR-0058 §3): "
            "stop the holder or give this profile its own ports; "
            "`vesma service status --all` diagnoses who holds what"
        )
    return tuple(refusals), tuple(problems)


def _write_doc(
    path: Path, doc: dict[str, object], *, file_mode: int, parent_mode: int
) -> str | None:
    """Atomic doc write: tmp + fsync + replace, then the target mode
    (the tmp file lands 0600 from mkstemp; the window before chmod is
    the STRICTER mode, never wider).

    Ownership preservation (fix round 2, ADR-0058): a rewrite must never
    silently change WHO owns the registry. The replace swaps the file for
    a tmp owned by the effective uid — when an ADVISORY writer runs
    across the privilege boundary (a root-run migrate retiring rows in a
    USER-scope registry is the realistic case), the file would silently
    become root-owned and the owner's own next claim write would fail
    loud through no fault of theirs. The pre-replace owner (uid+gid,
    when stat succeeds) is therefore restored on the replaced file; a
    restore failure joins the returned problem line (advisory — never a
    raw raise)."""
    payload = json.dumps(doc, indent=2, sort_keys=True)
    try:
        try:
            owner = path.stat()
            owner_uid, owner_gid = owner.st_uid, owner.st_gid
        except OSError:
            owner_uid, owner_gid = None, None
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, parent_mode)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".instances-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
            os.chmod(path, file_mode)
            if owner_uid is not None and (owner_uid != os.geteuid()):
                # The replace made the file ours; give it back to whoever
                # owned it (root can always; a non-root restorer of a
                # foreign-owned file gets the advisory problem below).
                try:
                    os.chown(path, owner_uid, owner_gid if owner_gid is not None else -1)
                except OSError as exc:
                    return (
                        f"instance registry rewrite could not restore the previous "
                        f"owner of {path} (uid {owner_uid}): {exc} — the owner may "
                        "lose write access to their own registry"
                    )
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
    except OSError as exc:
        return f"instance registry update failed ({path}): {exc}"
    return None


__all__ = [
    "CLAIMS_KEY",
    "CLAIM_SCOPES",
    "DEFAULT_PROBE_BUDGET",
    "MAX_CLAIM_PORTS",
    "PROBE_HOST",
    "REGISTRY_VERSION",
    "STALE_KEY",
    "ClaimProbe",
    "ClaimsState",
    "Conflict",
    "InstanceClaim",
    "InstanceEntry",
    "ProbeBudget",
    "RegistryClaimError",
    "RegistryState",
    "claim",
    "find_conflicts",
    "forget_claim",
    "forget_home_rows",
    "forget_instance",
    "forget_profile_instance",
    "from_json_mapping",
    "iter_claims",
    "judge_install_ports",
    "load_claims",
    "load_registry",
    "mint_system_instance_id",
    "port_listening",
    "probe_claim",
    "record_instance",
    "record_system_profile_instance",
    "record_user_profile_instance",
    "refresh_claim_instance_id",
    "registry_path",
    "system_registry_confirms",
    "system_registry_path",
    "to_json_mapping",
    "user_registry_path",
]
