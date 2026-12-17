"""Minimal POSIX-ACL grant for the graph service user (card 991c7347,
owner directive 2026-12-11 «заявленный функционал должен работать»).

The isolated service (systemd ``User=vesma``) cannot traverse a private
home (mode 700), so registering/indexing a user tree refused — first as
a lie («root does not exist», card 63cc8061), then honestly («not
readable from the server context»). The grant opens ONLY the traversal
chain, as little as the graph needs:

* every ANCESTOR of the root (from the home itself down) gets
  ``u:<svc>:--x`` — traverse-only: the service can reach a named path
  but still cannot list the home or the intermediate directories;
* the ROOT itself gets ``u:<svc>:r-x`` — read the registered tree.

Pure user action: the invoker owns these directories, so no sudo is
involved. Inside a container the host-side ``setfacl`` runs through
``distrobox-host-exec`` (the self-update wave's system-leg pattern) —
the container's uid space must never decide the ACL target. Honest
blast radius, printed by the command: after the grant the service user
can read every WORLD-READABLE file under the home; private files
(0600/0700) stay private. ``revoke`` removes exactly the entries the
plan names."""

from __future__ import annotations

import errno
import getpass
import json
import logging
import os
import subprocess  # nosec B404 - the ACL transport IS subprocess (host setfacl/getfacl), the documented design
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

logger = logging.getLogger(__name__)


class GrantError(ValueError):
    """A refused grant/revoke (the CLI prints it, never a traceback)."""


@dataclass(frozen=True)
class AclEntry:
    """One ``setfacl`` target: the path and the ACL spec for it."""

    path: str
    spec: str  # e.g. "u:954:--x" / "u:954:r-x"


@dataclass(frozen=True)
class GrantPlan:
    """The full plan for one root: entries + the resolved service uid."""

    service_uid: int
    entries: tuple[AclEntry, ...]


def resolve_service_uid(passwd_path: str | None = None, service_user: str = "vesma") -> int:
    """Resolve the service user's numeric uid from the passwd file.

    Inside a container the HOST passwd is read first (the container's
    own user table does not carry the host's system users, and a uid
    resolved there would name the wrong ACL target)."""
    candidates = [passwd_path] if passwd_path else ["/run/host/etc/passwd", "/etc/passwd"]
    for candidate in candidates:
        try:
            with open(candidate, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    fields = line.rstrip("\n").split(":")
                    if len(fields) >= 3 and fields[0] == service_user:
                        return int(fields[2])
        except (OSError, ValueError):
            continue
    raise GrantError(
        f"service user {service_user!r} not found in passwd (looked at: "
        + ", ".join(candidates)
        + ") — is the system profile installed on the host?"
    )


def resolve_user_home(passwd_path: str | None = None) -> str:
    """The invoker's REAL home — the one the graph service must traverse.

    Inside a container the HOST passwd's home field wins (the service
    lives on the host filesystem; the container's home bind is a
    different tree and granting it would open nothing the service
    needs). On the host this is the passwd home too, falling back to
    the process ``$HOME`` when the user has no passwd line."""
    candidates: list[str]
    if passwd_path:
        candidates = [passwd_path]
    elif in_container():
        candidates = ["/run/host/etc/passwd"]
    else:
        candidates = ["/etc/passwd"]
    user = getpass.getuser()
    for candidate in candidates:
        try:
            with open(candidate, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    fields = line.rstrip("\n").split(":")
                    if len(fields) >= 6 and fields[0] == user:
                        home = fields[5].strip()
                        if home:
                            return home
        except (OSError, ValueError):
            continue
    return os.path.realpath(os.path.expanduser("~"))


def plan_grant(root: str, service_uid: int) -> GrantPlan:
    """The minimal ACL plan for one root (see the module docstring).

    Refuses roots outside the invoker's own home, the home itself and
    missing paths — the grant only ever touches directories the
    invoker owns."""
    if not isinstance(root, str) or not root.strip():
        raise GrantError("root is required and must be a non-empty string")
    if not os.path.isabs(root.strip()):
        raise GrantError("root must be an absolute path")
    real = os.path.realpath(os.path.expanduser(root.strip()))
    if not os.path.isdir(real):
        raise GrantError(f"root does not exist on disk: {root!r}")
    home = os.path.realpath(resolve_user_home())
    if real == home:
        raise GrantError("refusing to grant the home itself — pick a project tree inside it")
    prefix = home + os.sep
    if not (real + os.sep).startswith(prefix):
        raise GrantError(
            f"root {root!r} is outside your home ({home!r}) — the grant only "
            "touches directories you own (inside your home)"
        )
    rel = os.path.relpath(real, home)
    entries = [AclEntry(path=home, spec=f"u:{service_uid}:--x")]
    current = home
    for part in rel.split(os.sep)[:-1]:
        current = os.path.join(current, part)
        entries.append(AclEntry(path=current, spec=f"u:{service_uid}:--x"))
    entries.append(AclEntry(path=real, spec=f"u:{service_uid}:r-x"))
    return GrantPlan(service_uid=service_uid, entries=tuple(entries))


def expected_entries(root: str, service_uid: int) -> list[AclEntry]:
    """The ACL entries the service user's traversal of ``root`` REQUIRES
    (W1 zone re-verify, ArchCom 2026-12-14 tools-audit contract): the
    components of the realpath are walked from the filesystem root and
    the first one without world-execute is the traversal wall — from it
    down, every ancestor needs ``u:<uid>:--x`` and the root itself
    ``u:<uid>:r-x`` (exactly the shape :func:`plan_grant` lays for the
    canonical private-home case).

    This is the READ-ONLY variant of :func:`plan_grant` for the SERVICE
    context: no ownership gate (the service computes the plan for roots
    it may not own — or not even traverse) and no ``setfacl`` anywhere —
    the caller only compares the returned list against the live ACLs.
    A root whose every component is world-traversable yields an empty
    plan: nothing was ever required, so nothing can drift. A missing or
    stat-unverifiable root raises :class:`GrantError` (the caller — the
    startup re-verify loop — logs it and moves on; ghosthood is
    reported by the list/status surfaces, not here)."""
    if not isinstance(root, str) or not root.strip():
        raise GrantError("root is required and must be a non-empty string")
    if not os.path.isabs(root.strip()):
        raise GrantError("root must be an absolute path")
    real = os.path.realpath(os.path.expanduser(root.strip()))
    if not os.path.isdir(real):
        raise GrantError(f"root does not exist on disk: {root!r}")
    parts = [p for p in real.split(os.sep) if p]
    entries: list[AclEntry] = []
    current = "/"
    walled = False
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        spec = f"u:{service_uid}:{'r-x' if index == len(parts) - 1 else '--x'}"
        if walled:
            entries.append(AclEntry(path=current, spec=spec))
            continue
        try:
            mode = os.stat(current).st_mode
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                # The parent blocks traversal — this component is at-or-
                # below the wall: it needs an entry whatever its own mode.
                walled = True
                entries.append(AclEntry(path=current, spec=spec))
                continue
            raise GrantError(f"root cannot be verified: {current!r} (errno {exc.errno})") from exc
        if not mode & 0o001:  # no world-execute — the wall itself
            walled = True
            entries.append(AclEntry(path=current, spec=spec))
    return entries


def in_container() -> bool:
    """True when this process runs inside a distrobox/container — the host
    side is then reached through ``distrobox-host-exec``.

    Evidence: the distrobox/container env markers
    (``DISTROBOX_ENTER_PATH``, ``DISTROBOX_ENTER_ENV``, ``CONTAINER_ID``)
    or the container marker files (``/run/.containerenv``, ``/.dockerenv``).
    ``/run/host/etc/passwd`` alone is NOT evidence: an OSTree host carries
    ``/run/host`` too (systemd/tooling bind the host root there), and the
    6.19.0 misfire ran ``distrobox-host-exec`` ON the host because of it
    (owner report 2026-12-11 — the host's own grant refused)."""
    for var in ("DISTROBOX_ENTER_PATH", "DISTROBOX_ENTER_ENV", "CONTAINER_ID"):
        if os.environ.get(var, "").strip():
            return True
    return os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv")


def _host_argv(argv: list[str]) -> list[str]:
    if in_container():
        return ["distrobox-host-exec", "--", *argv]
    return list(argv)


def _removal_spec(spec: str) -> str:
    """``setfacl -x`` takes the entry NAME only — a spec carrying the
    permission triad (``u:954:--x``) is an invalid removal argument
    (live-host fact, card 991c7347): strip the triad for removals."""
    parts = spec.split(":")
    return ":".join(parts[:2])


def _run_setfacl(mode: str, plan: GrantPlan, *, dry_run: bool) -> list[dict[str, str]]:
    """Shared executor: ``setfacl -m`` applies, ``setfacl -x`` removes
    (name-only spec, see :func:`_removal_spec`). Idempotent by nature —
    re-granting an existing entry is a no-op on the host."""
    verb = "-m" if mode == "grant" else "-x"
    action = "granted" if mode == "grant" else "revoked"
    rows: list[dict[str, str]] = []
    for entry in plan.entries:
        if dry_run:
            rows.append({"path": entry.path, "spec": entry.spec, "action": "dry-run"})
            continue
        argv = [
            "setfacl",
            verb,
            entry.spec if mode == "grant" else _removal_spec(entry.spec),
            "--",
            entry.path,
        ]
        try:
            proc = subprocess.run(  # nosec B603 - fixed-argv host transport, args built from operator CLI input
                _host_argv(argv), capture_output=True, text=True, timeout=30, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GrantError(f"setfacl could not run for {entry.path}: {exc}") from exc
        if proc.returncode != 0:
            raise GrantError(
                f"setfacl failed for {entry.path} ({entry.spec}): "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
        rows.append({"path": entry.path, "spec": entry.spec, "action": action})
        logger.info("codegraph: ACL %s %s on %s", action, entry.spec, entry.path)
    return rows


def apply_grant(plan: GrantPlan, *, dry_run: bool = False) -> list[dict[str, str]]:
    """Apply the plan (idempotent); per-entry rows for the CLI output."""
    return _run_setfacl("grant", plan, dry_run=dry_run)


def revoke_grant(plan: GrantPlan, *, dry_run: bool = False) -> list[dict[str, str]]:
    """Remove exactly the entries the plan names."""
    return _run_setfacl("revoke", plan, dry_run=dry_run)


def home_for_plan() -> str:
    """The home the plans are computed against (test seam, mirrors
    ``plan_grant``'s resolve)."""
    return str(Path(os.path.realpath(os.path.expanduser("~"))))


# ── ZONE model (card 991c7347 redesign, owner directive 2026-12-11) ──────────
#
# The owner's verdict on per-project grants: «не нравится — надо
# нативно видеть любые проекты». The grant is therefore ZONE-scoped:
# one command per TOP-LEVEL directory (~/LABs, ~/WORK, …) — everything
# under a granted zone is natively visible, because project trees are
# world-readable by default; only the private home itself (mode 700)
# is the wall, and its traverse-only (--) entry is the unavoidable
# keystone EVERY zone's plan carries. A small state file records the
# granted zones, so revoke removes a shared chain entry only when the
# LAST zone using it is revoked.


def _state_path() -> str:
    """The grants journal — CANONICALLY on the HOST home (the ACLs are
    host-side, so a grant made from one box and listed from another (or
    from the host) must see the same journal; the 6.19.0 per-``$HOME``
    placement left each home with its own ledger)."""
    return os.path.join(resolve_user_home(), ".config", "vesma", "graph-grants.json")


def _legacy_state_paths() -> list[str]:
    """Pre-canonical journal placements (the 6.19.0 per-``$HOME`` form):
    the invoking process's own home, and — when this process runs on the
    HOST — every distrobox home's copy (the host sees all box homes on
    the shared filesystem; the 6.19.0 grants were journaled per box).
    Merged on read, never written after the fix."""
    paths: list[str] = [os.path.expanduser("~/.config/vesma/graph-grants.json")]
    canonical = _state_path()
    home = Path.home()
    for box_journal in sorted(home.glob(".distrobox/*/home/.config/vesma/graph-grants.json")):
        if str(box_journal) not in (canonical, paths[0]):
            paths.append(str(box_journal))
    return [p for p in paths if p != canonical]


def _load_zones() -> dict[int, list[str]]:
    zones: dict[int, list[str]] = {}
    for path in [_state_path(), *_legacy_state_paths()]:
        try:
            with open(path, encoding="utf-8") as handle:
                raw = json.load(handle)
            for uid, roots in raw.items():
                key = int(uid)
                merged = set(zones.get(key, [])) | {str(root) for root in roots}
                zones[key] = sorted(merged)
        except (OSError, ValueError, TypeError):
            continue
    return zones


def _save_zones(zones: dict[int, list[str]]) -> None:
    path = _state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True, mode=0o700)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({str(uid): roots for uid, roots in sorted(zones.items())}, handle, indent=1)
    os.replace(tmp, path)


def _zone_key(root: str) -> str:
    return os.path.realpath(os.path.expanduser(root.strip()))


def _revoke_one(entry: AclEntry) -> None:
    # "--" guards against a path that starts with "-" being parsed as
    # options (security spot-check 2026-12-11, card 991c7347).
    argv = ["setfacl", "-x", _removal_spec(entry.spec), "--", entry.path]
    try:
        proc = subprocess.run(  # nosec B603 - fixed-argv host transport, args built from operator CLI input
            _host_argv(argv), capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GrantError(f"setfacl could not run for {entry.path}: {exc}") from exc
    if proc.returncode != 0:
        raise GrantError(
            f"setfacl failed for {entry.path} ({entry.spec}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    logger.info("codegraph: ACL revoked %s on %s", entry.spec, entry.path)


class GrantsReport(TypedDict):
    """The :func:`list_grants` shape (typed for the strict CLI consumer)."""

    uid: int
    home: GrantRow
    zones: list[GrantRow]


class GrantRow(TypedDict):
    path: str
    spec: str
    state: str


def list_grants(service_user: str = "vesma") -> GrantsReport:
    """The issued grants as they stand NOW (owner directive 2026-12-11:
    «просматривать, какие доступы выданы»). The state journal is the
    ledger; ``getfacl`` through the transport is the truth — every zone
    root is checked live for the service user's entry, and the home
    traverse keystone is reported alongside.

    Returns the typed report for the CLI to render (``state`` is
    ``granted`` / ``MISSING (…)`` / ``drifted (perm …)``)."""
    uid = resolve_service_uid(service_user=service_user)
    home = os.path.realpath(resolve_user_home())

    def _live_state(path: str, expected: str) -> GrantRow:
        proc = subprocess.run(  # nosec B603 - fixed-argv host transport, args built from operator CLI input
            _host_argv(["getfacl", "-p", path]),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        combined = (proc.stderr or "") + (proc.stdout or "")
        if "No such file or directory" in combined:
            return {"path": path, "spec": expected, "state": "MISSING (path gone)"}
        if proc.returncode != 0:
            return {"path": path, "spec": expected, "state": "unknown (getfacl failed)"}
        marker = f"user:{service_user}:"
        perm = next(
            (line.split(":")[2] for line in proc.stdout.splitlines() if line.startswith(marker)),
            None,
        )
        if perm is None:
            return {"path": path, "spec": expected, "state": "MISSING (ACL absent)"}
        if perm == expected.split(":")[2]:
            return {"path": path, "spec": expected, "state": "granted"}
        return {"path": path, "spec": expected, "state": f"drifted (perm {perm})"}

    home_row = _live_state(home, f"u:{uid}:--x")
    zone_rows: list[GrantRow] = []
    for zone in sorted(set(_load_zones().get(uid, ()))):
        zone_rows.append(_live_state(_zone_key(zone), f"u:{uid}:r-x"))
    return {"uid": uid, "home": home_row, "zones": zone_rows}


#: Sidecar ``graph_meta`` key PREFIX of the LAST startup zone re-verify
#: verdict (W1, ArchCom 2026-12-14): the API service writes ONE stamp
#: per registered project per lifespan cycle, idempotently — an ISO
#: timestamp when the project's granted zone drifted, ``"0"`` when it
#: re-verified clean. The concrete per-project key is
#: :func:`vesma.storage.code_graph_store.zone_drift_key` (the same
#: length-prefixed, colon-safe discipline as the poisoned/last-indexed
#: keys); ``vesma doctor``'s graph visibility check (DR-27) surfaces a
#: non-``"0"`` value as a WARN pointing at ``vesma graph grant``. The
#: stamp is SERVICE-WRITTEN ONLY — the CLI never writes it; both
#: processes READ it (the sidecar DB is shared).
ZONE_DRIFT_META_KEY = "zone_drift"


def granted_zone_roots(service_user: str = "vesma") -> list[str]:
    """The granted zone roots for the service user, READ-ONLY from the
    grant journal (no ``getfacl``, no ``setfacl`` — the state files
    only). The public seam over :func:`_load_zones` for the startup
    re-verify and the doctor's graph visibility check: both need to
    know WHICH zones were granted without re-deriving the journal
    layout (canonical + legacy distrobox copies, merged on read)."""
    try:
        uid = resolve_service_uid(service_user=service_user)
    except GrantError:
        # A host without the service user cannot carry grants for it: the
        # grant plan is built FOR that uid, so no journal entry can exist.
        # The read path answers [] honestly — the doctor (DR-27) and the
        # startup re-verify harden: they degrade to "no zones known"
        # instead of breaking on hosts where the system profile is not
        # installed (grant time stays loud through plan_grant's own resolve).
        return []
    return list(_load_zones().get(uid, ()))


def zone_drift_rows(
    root: str, service_uid: int, *, service_user: str = "vesma"
) -> list[dict[str, str]]:
    """The expected traversal entries for ``root`` verified against the
    LIVE ACLs (read-only ``getfacl`` through the same host transport
    everywhere else in this module uses). One row per expected entry:
    ``granted`` when the exact triad is present, ``MISSING``/``drifted``
    when the entry is absent or its perms changed (the operator's
    ``chmod``/ACL wipe the journal cannot see), ``unknown`` when
    ``getfacl`` itself failed (no evidence — never reported as drift).

    Read-only by contract: NO ``setfacl`` call on any path — the
    service never mutates ACLs, it can only ask the operator to
    re-run the grant."""
    rows: list[dict[str, str]] = []
    for entry in expected_entries(root, service_uid):
        try:
            proc = subprocess.run(  # nosec B603 - fixed-argv host transport, args built from operator CLI input
                _host_argv(["getfacl", "-p", entry.path]),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.debug("codegraph: getfacl probe failed for %s: %s", entry.path, exc)
            rows.append(
                {"path": entry.path, "spec": entry.spec, "state": "unknown (getfacl failed)"}
            )
            continue
        combined = (proc.stderr or "") + (proc.stdout or "")
        if "No such file or directory" in combined:
            rows.append({"path": entry.path, "spec": entry.spec, "state": "MISSING (path gone)"})
            continue
        if proc.returncode != 0:
            rows.append(
                {"path": entry.path, "spec": entry.spec, "state": "unknown (getfacl failed)"}
            )
            continue
        perm = next(
            (
                line.split(":")[2]
                for line in proc.stdout.splitlines()
                if line.startswith(f"user:{service_uid}:")
                or line.startswith(f"user:{service_user}:")
            ),
            None,
        )
        if perm is None:
            rows.append({"path": entry.path, "spec": entry.spec, "state": "MISSING (ACL absent)"})
        elif perm == entry.spec.split(":")[2]:
            rows.append({"path": entry.path, "spec": entry.spec, "state": "granted"})
        else:
            rows.append({"path": entry.path, "spec": entry.spec, "state": f"drifted (perm {perm})"})
    return rows


def grant_zones(
    roots: list[str], service_user: str = "vesma", *, dry_run: bool = False
) -> list[dict[str, str]]:
    """Grant one or more zones; record them in the state file (skip the
    record on ``dry_run``). Per-entry rows for the CLI output."""
    uid = resolve_service_uid(service_user=service_user)
    plans = [plan_grant(root, uid) for root in roots]
    rows: list[dict[str, str]] = []
    for plan in plans:
        rows.extend(apply_grant(plan, dry_run=dry_run))
    if not dry_run:
        zones = _load_zones()
        granted = set(zones.get(uid, []))
        granted.update(_zone_key(root) for root in roots)
        zones[uid] = sorted(granted)
        _save_zones(zones)
    return rows


def revoke_zones(
    roots: list[str], service_user: str = "vesma", *, dry_run: bool = False
) -> tuple[list[dict[str, str]], list[str]]:
    """Revoke zones, multi-zone safe: an entry another still-granted
    zone needs is KEPT (row action says so); the chain is removed only
    when the last zone using it goes away. With no state file the full
    chain of the named zones is removed (legacy behavior) — re-grant
    other zones afterwards if there were any. Returns the rows and the
    remaining granted zones for the CLI output."""
    uid = resolve_service_uid(service_user=service_user)
    revoked_keys = {_zone_key(root) for root in roots}
    plans = [plan_grant(root, uid) for root in roots]
    zones = _load_zones()
    remaining = set(zones.get(uid, [])) - revoked_keys
    # ``setfacl -x u:<uid>`` removes the user's WHOLE entry on a path —
    # perms and all (live-host fact, card 991c7347). The keep-decision is
    # therefore PATH-based: if any still-granted zone plans an entry on
    # that path at all, the entry must survive, whatever its triad.
    kept_paths: set[str] = set()
    for zone in sorted(remaining):
        try:
            for entry in plan_grant(zone, uid).entries:
                kept_paths.add(entry.path)
        except GrantError:
            continue  # a vanished zone contributes nothing to keep
    rows: list[dict[str, str]] = []
    for plan in plans:
        for entry in plan.entries:
            if entry.path in kept_paths:
                rows.append(
                    {
                        "path": entry.path,
                        "spec": entry.spec,
                        "action": "kept (another zone needs it)",
                    }
                )
                continue
            if dry_run:
                rows.append({"path": entry.path, "spec": entry.spec, "action": "dry-run"})
                continue
            _revoke_one(entry)
            rows.append({"path": entry.path, "spec": entry.spec, "action": "revoked"})
    if not dry_run:
        if remaining:
            zones[uid] = sorted(remaining)
        else:
            zones.pop(uid, None)  # no leftover empty keys in the state
        _save_zones(zones)
    return rows, sorted(remaining)
