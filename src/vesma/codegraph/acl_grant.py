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

import getpass
import json
import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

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


def in_container() -> bool:
    """True when this process runs inside a container whose passwd does
    not describe the host (distrobox keeps host execution reachable via
    ``distrobox-host-exec``)."""
    if os.path.exists("/run/host/etc/passwd"):
        return True
    return bool(os.environ.get("DISTROBOX_ENTER_PATH"))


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
            proc = subprocess.run(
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
    return os.path.expanduser("~/.config/vesma/graph-grants.json")


def _load_zones() -> dict[int, list[str]]:
    try:
        with open(_state_path(), encoding="utf-8") as handle:
            raw = json.load(handle)
        return {int(uid): [str(root) for root in roots] for uid, roots in raw.items()}
    except (OSError, ValueError, TypeError):
        return {}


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
        proc = subprocess.run(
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
