"""``vesma self-update`` — the one-command self-update orchestrator (card 59644749).

The single door for updating an installation. One run is::

    inventory → check PyPI → plan (printed BEFORE anything changes) →
    confirmation → apply → health gates → report

with an automatic rollback when a gate degrades, and a first-class
``rollback`` subcommand.

Inventory legs, in ACTION order: the user CLI (the pip dist this vesma runs
from), the integration pack, the hooks wrapper, the system profile
(``vesma system update`` through ``sudo -n``), the ``vesma.service`` unit.
The plan lists the two system legs right after the user CLI; the steps run
in the order above, so the window "symlink switched — service not yet
restarted" stays as short as possible.

The hand-over rule — a process never works on ``mixed`` code. As soon as the
on-disk version differs from the running one, the remaining steps run in a
CHILD process of the new binary and the parent only supervises (waits, then
reports or rolls back). The state crosses the process boundary through ONE
file — the snapshot (``~/.local/share/vesma/self-update/snapshot.json``) —
so a re-run after a crash resumes an unfinished snapshot without asking
again. An ``flock`` on the catalog refuses a parallel run; the lock is
handed to the child BY FD, so it is never released between supervisor and
child.

Every external effect is a module-level seam (``_capture``, ``_spawn_child``,
``_http_status``, ``_fetch_changelog``, …) — the tests drive tmp fixtures
and never touch pip, sudo, systemctl, the network or the real home.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import logging
import os
import re
import shlex
import shutil
import subprocess  # nosec B404 - fixed argv readlink/ls/systemctl/sudo flows, no shell
import sysconfig
import time
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, TypeGuard

import typer
from rich.console import Console

from vesma import __version__, updates
from vesma.cli import update_cmd as uc
from vesma.cli.integration import IntegrationManager, load_targets
from vesma.fs_hardening import ensure_private_dir
from vesma.service import fhs
from vesma.service.layout import _atomic_write_text
from vesma.updates import version_key

logger = logging.getLogger(__name__)

# ── exit codes (the closed set of the command) ───────────────────────────────
#: 0 — up to date, or applied with every required gate green.
EXIT_OK: Final[int] = 0
#: 1 — refused before any change / the user-CLI leg failed / snapshot corrupt.
EXIT_REFUSED: Final[int] = 1
#: 2 — applied, then AUTO-ROLLED BACK (the installation was returned).
EXIT_ROLLED_BACK: Final[int] = 2
#: 3 — ROLLBACK INCOMPLETE: a mixed state that needs attention.
EXIT_ROLLBACK_INCOMPLETE: Final[int] = 3

# ── the snapshot catalog ─────────────────────────────────────────────────────
SNAPSHOT_SCHEMA: Final[int] = 1
_CATALOG_DIRNAME: Final[str] = "self-update"
_SNAPSHOT_FILENAME: Final[str] = "snapshot.json"
_HOOKS_BACKUP_DIRNAME: Final[str] = "hooks-backup"
_LOCK_FILENAME: Final[str] = "lock"
#: A supervisor passes its held lock to the hand-over child through this
#: variable (the fd number); the child adopts it and removes the variable.
_LOCK_FD_ENV: Final[str] = "VESMA_SELF_UPDATE_LOCK_FD"

# ── the machine ──────────────────────────────────────────────────────────────
_HOST_EXEC: Final[str] = "distrobox-host-exec"
_SUDO: Final[str] = "sudo"
_HOOKS_PACKAGE_DIR: Final[str] = "_zcode_hooks"
#: The canon port table (ArchCom 2026-11-06 addendum): 8787 = core REST/MCP.
#: ``GET /health`` is the unauthenticated liveness probe — the REST gate.
_CORE_REST_PORT: Final[int] = 8787

_INSTALLED: Final[str] = "installed"
_ABSENT: Final[str] = "absent"
_UNREACHABLE: Final[str] = "unreachable"

_OK: Final[str] = "ok"
_PRE_EXISTING: Final[str] = "pre-existing"
_FAILED: Final[str] = "failed"

#: A version token before it enters a pip spec or a URL: digits, letters,
#: ``. + -`` — nothing that can carry a path, a query or whitespace. The
#: contract spells the class ``^[0-9A-Za-z.+-]+$``; the end is anchored with
#: ``\Z`` because ``$`` also matches in front of a trailing newline, and
#: ``"6.19.0\n"`` must fail the validation (it enters a URL).
_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"[0-9A-Za-z.+-]+\Z")
#: A snapshot string that becomes a FILE NAME (a hook script, a component)
#: — no separators, no leading dot: the snapshot is a file on disk, and a
#: name that escapes its directory must fail the validation, not the write.
_SAFE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")

_READ_TIMEOUT_S: Final[int] = 60
_PROBE_TIMEOUT_S: Final[int] = 30
_VERSION_TIMEOUT_S: Final[int] = 180
_SYSTEM_UPDATE_TIMEOUT_S: Final[int] = 1800
_RESTART_TIMEOUT_S: Final[int] = 300

#: The contract's own spelling of "three in a row" (the plan and the gate
#: lines): RUF001 reads the multiplication sign as ambiguous — it is the
#: spec's glyph, not a typo.
_REST_TIMES: Final[str] = "×3"  # noqa: RUF001 - the spec's glyph for three 200 in a row

#: Health polling: attempts times interval bound the wait for a restarted
#: service to come back.
_HEALTH_ATTEMPTS: Final[int] = 45
_HEALTH_INTERVAL_S: Final[float] = 2.0
_REST_STREAK: Final[int] = 3

_CHANGELOG_URL: Final[str] = (
    "https://raw.githubusercontent.com/vesmaro/vesma/v{version}/CHANGELOG.md"
)
_CHANGELOG_TIMEOUT_S: Final[float] = 5.0
_CHANGELOG_MAX_BYTES: Final[int] = 1 << 20
_CHANGELOG_MAX_LINES: Final[int] = 80
_CHANGELOG_HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^##\s*\[(?P<version>[^\]\s]+)\]")

#: Fixed columns — plain text, never a rich table: the plan must not depend
#: on the terminal width and must be byte-stable between two dry-runs.
_ROW: Final[str] = "  {:<19}{:<17}{:<15}{}"


# ── typed outcomes ───────────────────────────────────────────────────────────


class RefusalError(Exception):
    """A refusal BEFORE any mutation — exit 1, nothing was touched.

    ``hints`` are the remediation lines (what to run instead).
    """

    def __init__(self, message: str, *hints: str) -> None:
        super().__init__(message)
        self.hints = hints


class SnapshotError(RefusalError):
    """The snapshot is corrupted or foreign — no run may build on it."""


class StepFailureError(Exception):
    """One apply/rollback step failed; the driver decides what follows."""


class Status(StrEnum):
    """The snapshot's place in the state machine.

    ``planned → user_cli_applied → applied``; a failure or a rollback walks
    ``failed | rolling_back → rolled_back | rollback_failed``.
    """

    PLANNED = "planned"
    USER_CLI_APPLIED = "user_cli_applied"
    APPLIED = "applied"
    FAILED = "failed"
    ROLLING_BACK = "rolling_back"
    ROLLED_BACK = "rolled_back"
    ROLLBACK_FAILED = "rollback_failed"


@dataclasses.dataclass(frozen=True)
class Target:
    """The version this run aims at and where the answer came from."""

    version: str
    source: str  # "PyPI latest" | "cached"


@dataclasses.dataclass(frozen=True)
class IntegrationLeg:
    """One detected harness, verified against the version the run aims at."""

    name: str
    deployed: str | None  # the highest deployed stamp, without the ``v``
    stale: int
    missing: int

    @property
    def action(self) -> str:
        return "update" if (self.stale or self.missing) else _OK


@dataclasses.dataclass(frozen=True)
class HooksLeg:
    """The wrapper scripts against the packaged copy of the RUNNING version."""

    present: bool  # the wrapper directory exists — absent means "leave it so"
    comparable: bool  # the packaged copy was found
    names: tuple[str, ...]
    differing: tuple[str, ...]
    missing: tuple[str, ...]

    @property
    def stale(self) -> tuple[str, ...]:
        return (*self.differing, *self.missing)

    @property
    def state(self) -> str:
        if not self.present:
            return _ABSENT
        return "stale" if self.stale else "current"


@dataclasses.dataclass(frozen=True)
class SystemLeg:
    """The system profile as seen from here (possibly through the transport)."""

    state: str  # installed | absent | unreachable
    version: str | None
    components: tuple[str, ...]
    detail: str = ""


@dataclasses.dataclass(frozen=True)
class Health:
    """The system legs' health as observed while the plan was built."""

    service_active: bool | None  # None — not in scope / not applicable
    rest_ok: bool | None
    rest_detail: str
    rest_url: str


@dataclasses.dataclass(frozen=True)
class HealthBaseline:
    """The pre-update health — the baseline of the degradation rule.

    A health gate that was ALREADY red before the update never triggers a
    rollback (it prints as ``PRE-EXISTING``); ``None`` means "not in scope".
    """

    service_active: bool | None = None
    rest_ok: bool | None = None


@dataclasses.dataclass(frozen=True)
class Transport:
    """How the system legs reach the system profile.

    ``prefix`` is empty for the local transport and ``("distrobox-host-exec",)``
    inside a container whose host carries the profile. Elevation is always
    the SUFFIX of the transport: ``<prefix> sudo -n <abs> vesma system update``.
    """

    prefix: tuple[str, ...]
    label: str
    reachable: bool = True
    detail: str = ""

    def argv(self, *tail: str) -> list[str]:
        return [*self.prefix, *tail]

    def elevated(self, *tail: str) -> list[str]:
        return self.argv(_SUDO, "-n", *tail)

    def render_elevated(self, *tail: str) -> str:
        return " ".join(self.elevated(*tail))


@dataclasses.dataclass(frozen=True)
class Inventory:
    """Everything the plan is built from — read-only, one pass."""

    scope: uc.Scope
    target: Target
    dist: str
    installed: str
    #: the version of the binary that runs the remaining steps: the target
    #: when the user CLI moves, else the running (e.g. local build) one —
    #: ``vesma system update`` always materializes the RUNNING build.
    binary_version: str
    integrations: tuple[IntegrationLeg, ...]
    hooks: HooksLeg
    system: SystemLeg
    service: str | None
    health: Health
    transport: Transport
    console_script: Path | None


@dataclasses.dataclass(frozen=True)
class Step:
    name: str
    state: str


@dataclasses.dataclass(frozen=True)
class Snapshot:
    """The rollback record — ONE file, the last update (schema 1)."""

    status: Status
    confirmed: bool
    scope: uc.Scope
    created_at: str
    updated_at: str
    from_user_cli: str
    from_system: str | None
    from_system_components: tuple[str, ...]
    from_integration: dict[str, str | None]
    from_hooks: str
    to_user_cli: str
    to_system: str | None
    to_integration: dict[str, str]
    binary: str
    steps: tuple[Step, ...]
    failure: str | None
    hooks_backup: tuple[str, ...]
    health_before: HealthBaseline

    def step_state(self, name: str) -> str | None:
        return next((step.state for step in self.steps if step.name == name), None)

    def with_step(self, name: str, state: str) -> Snapshot:
        kept = tuple(step for step in self.steps if step.name != name)
        return dataclasses.replace(self, steps=(*kept, Step(name, state)))

    def to_doc(self) -> dict[str, Any]:
        return {
            "schema": SNAPSHOT_SCHEMA,
            "status": self.status.value,
            "confirmed": self.confirmed,
            "scope": self.scope.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "from": {
                "user_cli": self.from_user_cli,
                "system": self.from_system,
                "system_components": list(self.from_system_components),
                "integration": self.from_integration,
                "hooks_wrapper": self.from_hooks,
            },
            "to": {
                "user_cli": self.to_user_cli,
                "system": self.to_system,
                "integration": self.to_integration,
            },
            "binary": self.binary,
            "steps": [{"name": step.name, "state": step.state} for step in self.steps],
            "failure": self.failure,
            "hooks_backup": list(self.hooks_backup),
            "health_before": {
                "service_active": self.health_before.service_active,
                "rest_ok": self.health_before.rest_ok,
            },
        }


@dataclasses.dataclass(frozen=True)
class Gate:
    """One post-update (or post-rollback) check.

    ``leg`` is the leg a ``ROLLBACK INCOMPLETE`` table names for this gate.
    """

    name: str
    leg: str
    expected: str
    observed: str
    state: str  # ok | pre-existing | failed


@dataclasses.dataclass(frozen=True)
class _Lock:
    """A held exclusive ``flock`` on ``<catalog>/lock``.

    An ADOPTED lock (inherited from the supervisor through
    :data:`_LOCK_FD_ENV`) is never closed by its holder: the process exit
    releases it, and meanwhile the supervisor's own descriptor keeps the ONE
    lock alive across the hand-over.
    """

    fd: int
    adopted: bool

    def close(self) -> None:
        if not self.adopted:
            with contextlib.suppress(OSError):
                os.close(self.fd)


@dataclasses.dataclass(frozen=True)
class _Run:
    """What one process holds for the duration of its share of the run."""

    lock: _Lock
    verbose: bool
    #: True for a hand-over child: a parent supervisor owns the rollback.
    supervised: bool


# ── seams (injection points for tests) ───────────────────────────────────────


def _say(text: str) -> None:
    """One chunk of engine output — plain text with fixed columns.

    The plan must not depend on the terminal width and must be byte-stable
    between two dry-runs: no timestamps, no durations, no PIDs.
    """
    typer.echo(text)


def _capture(
    argv: list[str], *, timeout: int = _READ_TIMEOUT_S
) -> subprocess.CompletedProcess[str] | None:
    """Run ``argv`` captured — the ``update_cmd`` subprocess seam, reused."""
    return uc._run_cmd(argv, timeout=timeout)


def _run_inherit(argv: list[str]) -> int | None:
    """Run ``argv`` with the INHERITED stdio.

    The sudo password prompt needs the operator's terminal, so nothing is
    captured here.
    """
    try:
        return subprocess.run(  # nosec B603 - fixed argv (`sudo true`), stdio inherited for the prompt
            argv, check=False
        ).returncode
    except OSError:
        return None


def _spawn_child(argv: list[str], *, lock_fd: int) -> int:
    """The hand-over: ``<binary> self-update --yes [--scope user]``.

    The child inherits stdio (its step and gate lines stream to the
    operator) and the lock fd — the lock is never released in between.
    """
    env = dict(os.environ)
    env[_LOCK_FD_ENV] = str(lock_fd)
    child = subprocess.run(  # nosec B603 - the hand-over child: fixed `vesma self-update --yes` argv, no shell
        argv, check=False, pass_fds=(lock_fd,), env=env
    )
    return child.returncode


def _http_status(url: str, timeout: float = 2.0) -> int | None:
    """One ``GET`` — the HTTP status, or ``None`` when nothing answered."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # nosec B310 - loopback /health probe of the canon core URL
            status: int = response.status  # urlopen is typed Any
            return status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _fetch_changelog(url: str) -> str:
    """GET the CHANGELOG of one tag — DATA: printed sanitized, never executed."""
    request = urllib.request.Request(
        url, headers={"User-Agent": f"vesma/{__version__} (self-update changelog excerpt)"}
    )
    with urllib.request.urlopen(request, timeout=_CHANGELOG_TIMEOUT_S) as response:  # nosec B310 - fixed https raw.githubusercontent URL; the version token is regex-validated before it enters the URL
        body: bytes = response.read(_CHANGELOG_MAX_BYTES)  # urlopen is typed Any
    return body.decode("utf-8", errors="replace")


def _fetch_latest(dist: str) -> str:
    return updates.fetch_latest(dist)


def _detect_dist() -> tuple[str, str] | None:
    return updates.detect_installed_dist()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _running_version() -> str:
    """The version of the code IN MEMORY (not of the package on disk)."""
    return __version__


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ── small text helpers ───────────────────────────────────────────────────────


def _clean(text: str) -> str:
    """Strip control and format characters — everything except ``\\n`` / ``\\t``.

    For DATA that is only ever printed: a fetched CHANGELOG, a subprocess
    tail. Beyond the ``Cc`` controls this also drops ``Cf`` format
    characters (bidi overrides, zero-width joiners) — the terminal-spoofing
    class a controls-only strip leaves open.
    """
    return "".join(
        ch for ch in text if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf")
    )


def _plain(marker: str) -> str:
    """A rich marker without its markup (``[red]✗[/red]`` → ``✗``)."""
    return re.sub(r"\[/?[a-z]+\]", "", marker)


def _display(path: Path | str) -> str:
    """A path for humans — the home abbreviated to ``~``."""
    text = str(path)
    home = str(Path.home())
    return f"~{text[len(home) :]}" if home and text.startswith(home + os.sep) else text


def _proc_tail(proc: subprocess.CompletedProcess[str] | None, lines: int = 6) -> str:
    """The last lines of a failed subprocess, as one sanitized line."""
    if proc is None:
        return "could not run"
    chunks = [chunk.strip() for chunk in (proc.stdout, proc.stderr) if chunk and chunk.strip()]
    if not chunks:
        return f"rc {proc.returncode}, no output"
    tail = "\n".join(chunks).splitlines()[-lines:]
    return _clean(f"rc {proc.returncode}: " + " | ".join(tail))


def _proc_ok(
    proc: subprocess.CompletedProcess[str] | None,
) -> TypeGuard[subprocess.CompletedProcess[str]]:
    return proc is not None and proc.returncode == 0


def _version_token_present(expected: str, output: str) -> bool:
    """Token-boundary version match (the ``system_update`` probe's rule):
    ``6.19.0`` must NOT match ``6.19.01`` / ``6.19.0rc1`` / ``16.19.0``."""
    pattern = rf"(?<![0-9A-Za-z_.-]){re.escape(expected)}(?![0-9A-Za-z_.-])"
    return re.search(pattern, output) is not None


def _reports_version(argv: list[str], expected: str) -> tuple[bool, str]:
    """Does ``<binary> --version`` (``argv``) report ``expected`` as a token?"""
    proc = _capture(argv, timeout=_VERSION_TIMEOUT_S)
    if proc is None:
        return False, "did not run"
    if proc.returncode != 0:
        return False, _proc_tail(proc)
    output = proc.stdout.strip()
    if _version_token_present(expected, output):
        return True, _clean(output.splitlines()[0] if output else "")
    return False, _clean(output[:200]) or "no output"


# ── the catalog: snapshot + lock ─────────────────────────────────────────────


def _catalog_dir() -> Path:
    """``~/.local/share/vesma/self-update`` — the own home, never a foreign one."""
    return Path.home() / ".local" / "share" / "vesma" / _CATALOG_DIRNAME


def _hooks_dir() -> Path:
    """Where the runbook installs the wrapper scripts (``install -m 755 …``)."""
    return Path.home() / ".local" / "share" / "vesma" / "zcode-hooks"


def _hooks_backup_dir() -> Path:
    return _catalog_dir() / _HOOKS_BACKUP_DIRNAME


def _snapshot_path() -> Path:
    return _catalog_dir() / _SNAPSHOT_FILENAME


def _parse_snapshot(doc: object, path: Path) -> Snapshot:
    """Schema-1 validation, fail-closed: a corrupted or foreign file refuses."""

    def corrupt(detail: str) -> SnapshotError:
        return SnapshotError(
            f"the self-update snapshot {path} is corrupted ({detail})",
            "nothing was changed — the file only records the last update: inspect it, "
            "move it away, then re-run",
        )

    def mapping(value: object, what: str) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise corrupt(f"{what} is not an object")
        return value

    def text(value: object, what: str) -> str:
        if not isinstance(value, str):
            raise corrupt(f"{what} is not a string")
        return value

    def opt_text(value: object, what: str) -> str | None:
        return None if value is None else text(value, what)

    def version(value: object, what: str) -> str:
        token = text(value, what)
        if not _VERSION_RE.match(token):
            raise corrupt(f"{what} is not a version token")
        return token

    def name(value: object, what: str) -> str:
        token = text(value, what)
        if not _SAFE_NAME_RE.match(token):
            raise corrupt(f"{what} is not a plain name")
        return token

    def flag(value: object, what: str) -> bool | None:
        if value is None or isinstance(value, bool):
            return value
        raise corrupt(f"{what} is not true/false")

    def opt_version(value: object, what: str) -> str | None:
        return None if value is None else version(value, what)

    def stamps(value: object, what: str) -> dict[str, str | None]:
        parsed: dict[str, str | None] = {}
        for key, item in mapping(value, what).items():
            deployed = opt_text(item, f"{what} value")
            if deployed is not None:
                deployed = "v" + version(deployed.removeprefix("v"), f"{what} stamp")
            parsed[name(key, f"{what} key")] = deployed
        return parsed

    def target_stamps(value: object, what: str) -> dict[str, str]:
        """The ``to`` side: every target carries a version."""
        parsed = {
            key: opt_text(item, f"{what} value") for key, item in mapping(value, what).items()
        }
        for key, deployed in parsed.items():
            if deployed is None:
                raise corrupt(f"{what}.{key} carries no version")
        return {
            name(key, f"{what} key"): "v" + version(str(item).removeprefix("v"), f"{what} stamp")
            for key, item in parsed.items()
        }

    root = mapping(doc, "the file")
    if root.get("schema") != SNAPSHOT_SCHEMA:
        raise corrupt(f"schema {root.get('schema')!r} is not {SNAPSHOT_SCHEMA}")
    try:
        status = Status(text(root.get("status"), "status"))
        scope = uc.Scope(text(root.get("scope"), "scope"))
    except ValueError as exc:
        raise corrupt(str(exc)) from exc
    confirmed = root.get("confirmed")
    if not isinstance(confirmed, bool):
        raise corrupt("confirmed is not true/false")
    from_doc = mapping(root.get("from"), "from")
    to_doc = mapping(root.get("to"), "to")
    raw_steps = root.get("steps")
    if not isinstance(raw_steps, list):
        raise corrupt("steps is not a list")
    steps = tuple(
        Step(
            name=name(entry.get("name"), "step name"),
            state=text(entry.get("state"), "step state"),
        )
        for entry in (mapping(item, "a step") for item in raw_steps)
    )
    raw_components = from_doc.get("system_components", [])
    raw_backup = root.get("hooks_backup", [])
    if not isinstance(raw_components, list) or not isinstance(raw_backup, list):
        raise corrupt("system_components / hooks_backup are not lists")
    baseline = mapping(root.get("health_before", {}), "health_before")
    return Snapshot(
        status=status,
        confirmed=confirmed,
        scope=scope,
        created_at=text(root.get("created_at"), "created_at"),
        updated_at=text(root.get("updated_at"), "updated_at"),
        from_user_cli=version(from_doc.get("user_cli"), "from.user_cli"),
        from_system=opt_version(from_doc.get("system"), "from.system"),
        from_system_components=tuple(name(item, "a component name") for item in raw_components),
        from_integration=stamps(from_doc.get("integration", {}), "from.integration"),
        from_hooks=text(from_doc.get("hooks_wrapper"), "from.hooks_wrapper"),
        to_user_cli=version(to_doc.get("user_cli"), "to.user_cli"),
        to_system=opt_version(to_doc.get("system"), "to.system"),
        to_integration=target_stamps(to_doc.get("integration", {}), "to.integration"),
        binary=text(root.get("binary"), "binary"),
        steps=steps,
        failure=opt_text(root.get("failure"), "failure"),
        hooks_backup=tuple(name(item, "a backup name") for item in raw_backup),
        health_before=HealthBaseline(
            service_active=flag(baseline.get("service_active"), "health_before.service_active"),
            rest_ok=flag(baseline.get("rest_ok"), "health_before.rest_ok"),
        ),
    )


def _load_snapshot() -> Snapshot | None:
    """The stored snapshot, validated — or ``None`` when there is none."""
    path = _snapshot_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SnapshotError(f"the self-update snapshot {path} cannot be read: {exc}") from exc
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise SnapshotError(
            f"the self-update snapshot {path} is not valid JSON ({exc})",
            "nothing was changed — the file only records the last update: inspect it, "
            "move it away, then re-run",
        ) from exc
    snap = _parse_snapshot(doc, path)
    own = _console_script(uc._install_shape())
    if own is not None and str(own) != snap.binary:
        # The binary recorded here is what the system leg runs under
        # sudo -n: a snapshot of ANOTHER installation must never drive it.
        raise SnapshotError(
            f"the self-update snapshot {path} records another installation "
            f"(binary {snap.binary}, this environment's is {own})",
            "nothing was changed — move the file away, then re-run",
        )
    return snap


def _write_snapshot(snap: Snapshot) -> None:
    """0700 catalog, 0600 file, tmp + ``os.replace`` — a crash never truncates it."""
    path = _snapshot_path()
    ensure_private_dir(path.parent)
    _atomic_write_text(path, json.dumps(snap.to_doc(), indent=2) + "\n", 0o600)


def _record(snap: Snapshot, **changes: Any) -> Snapshot:
    """Persist one state transition — the durable truth a re-run resumes from."""
    snap = dataclasses.replace(snap, updated_at=_now(), **changes)
    _write_snapshot(snap)
    logger.info(
        "self-update: status=%s from=%s to=%s scope=%s failure=%s",
        snap.status.value,
        snap.from_user_cli,
        snap.to_user_cli,
        snap.scope.value,
        snap.failure,
    )
    return snap


def _unfinished(snap: Snapshot | None) -> Snapshot | None:
    """A confirmed snapshot whose update did not finish — to resume or to roll back.

    ``planned`` / ``user_cli_applied`` resume forward; ``rolling_back`` and a
    ``failed`` update whose user CLI already moved continue the rollback. A
    ``failed`` snapshot whose user-CLI leg never completed is a finished
    (failed) record: nothing was applied, a new plan may replace it.
    """
    if snap is None or not snap.confirmed:
        return None
    if snap.status in (Status.PLANNED, Status.USER_CLI_APPLIED, Status.ROLLING_BACK):
        return snap
    if snap.status is Status.FAILED and snap.step_state("user_cli") == "done":
        return snap
    return None


def _adopt_handover_lock(path: Path, handover: str | None) -> int | None:
    """The lock fd a supervisor passed to this hand-over child, if any.

    The child inherits the supervisor's open lock file description, so the
    ONE lock stays held across the process boundary. The fd number arrives
    through the environment — untrusted input: it is adopted only when it
    really is our lock file (same inode). Anything else is ignored and a
    fresh lock is taken instead (which then refuses when the real lock is
    held elsewhere).
    """
    if handover is None or not handover.isdigit():
        return None
    fd = int(handover)
    try:
        mine, theirs = path.stat(), os.fstat(fd)
    except OSError:
        return None
    same_file = (theirs.st_dev, theirs.st_ino) == (mine.st_dev, mine.st_ino)
    return fd if same_file else None


@contextlib.contextmanager
def _locked(handover: str | None) -> Iterator[_Lock]:
    """Take the catalog lock before the first mutation; a parallel run refuses."""
    catalog = _catalog_dir()
    try:
        ensure_private_dir(catalog)
    except OSError as exc:
        raise RefusalError(f"the self-update catalog {catalog} cannot be created: {exc}") from exc
    path = catalog / _LOCK_FILENAME
    adopted = _adopt_handover_lock(path, handover)
    if adopted is not None:
        yield _Lock(adopted, adopted=True)
        return
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise RefusalError(f"the self-update lock {path} cannot be opened: {exc}") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise RefusalError(
            "another `vesma self-update` run is in progress — this run changes nothing",
            f"lock: {_display(path)} — wait for that run to finish, then re-run",
        ) from exc
    lock = _Lock(fd, adopted=False)
    try:
        yield lock
    finally:
        lock.close()


# ── reading the machine (inventory inputs) ───────────────────────────────────


def _system_paths() -> tuple[Path, Path, Path, str]:
    """``(engine venv link, component venvs root, system binary, unit name)``."""
    engine_link = fhs.system_venv_engine()
    unit = fhs.system_unit_path().name
    return engine_link, fhs.system_venvs_root(), engine_link / "bin" / "vesma", unit


def _transport() -> Transport:
    """Local, ``distrobox-host-exec``, or unreachable.

    The system legs go local whenever the profile is visible here; only a
    container that does NOT see it borrows the host through
    ``distrobox-host-exec``. A container without that bridge cannot reach
    the profile at all — reported as unreachable, never guessed.
    """
    engine_link, venvs_root, _, _ = _system_paths()
    if os.path.lexists(engine_link) or venvs_root.is_dir():
        return Transport((), "local")
    if not uc._distrobox_context()[0]:
        return Transport((), "local")
    if shutil.which(_HOST_EXEC) is None:
        return Transport(
            (), "unreachable", reachable=False, detail=f"inside a container without {_HOST_EXEC}"
        )
    return Transport((_HOST_EXEC,), f"{_HOST_EXEC} (inside container)")


def _read_system(transport: Transport) -> SystemLeg:
    """``readlink <engine venv>`` + ``ls -1 <venvs root>``, through the transport."""
    if not transport.reachable:
        return SystemLeg(_UNREACHABLE, None, (), transport.detail)
    engine_link, venvs_root, _, _ = _system_paths()
    link = _capture(transport.argv("readlink", str(engine_link)), timeout=_PROBE_TIMEOUT_S)
    if link is None:
        return SystemLeg(_UNREACHABLE, None, (), "readlink did not run")
    if link.returncode != 0:
        return SystemLeg(_ABSENT, None, ())
    version = Path(link.stdout.strip()).name.removeprefix("venv-")
    components: list[str] = []
    listing = _capture(transport.argv("ls", "-1", str(venvs_root)), timeout=_PROBE_TIMEOUT_S)
    if _proc_ok(listing):
        # ``<name>`` are the component symlinks; ``<name>-<rev>`` the
        # materialized revisions beside them (the current and leftover ones).
        # A revision is told by the symlink it belongs to, not by its suffix:
        # a component's own name may carry a digit after a dash.
        entries = sorted(name.strip() for name in listing.stdout.splitlines() if name.strip())
        components = [
            entry
            for entry in entries
            if not any(other != entry and entry.startswith(f"{other}-") for other in entries)
        ]
    return SystemLeg(_INSTALLED, version, tuple(components))


def _service_state(transport: Transport) -> str | None:
    """``systemctl is-active vesma.service`` — the unit state, or ``None``."""
    if not transport.reachable:
        return None
    proc = _capture(
        transport.argv("systemctl", "is-active", _system_paths()[3]), timeout=_PROBE_TIMEOUT_S
    )
    if proc is None:
        return None
    state = proc.stdout.strip()
    # is-active exits 0 for `active` and 3 for every other KNOWN state.
    return state if state and proc.returncode in (0, 3) else None


def _rest_url() -> str:
    return f"http://127.0.0.1:{_CORE_REST_PORT}/health"


def _rest_detail(status: int | None) -> str:
    if status is None:
        return "no answer"
    return _OK if status == 200 else f"HTTP {status}"


def _observe_health(transport: Transport, system: SystemLeg) -> Health:
    url = _rest_url()
    if system.state != _INSTALLED:
        return Health(None, None, "not applicable", url)
    state = _service_state(transport)
    status = _http_status(url)
    return Health(
        service_active=None if state is None else state == "active",
        rest_ok=status == 200,
        rest_detail=_rest_detail(status),
        rest_url=url,
    )


def _console_script(shape: uc.InstallShape) -> Path | None:
    """The ``vesma`` console script of the running environment.

    The absolute path root executes for the system leg — the same trust as
    the standing ``sudo <abs-path> vesma system update`` ritual; the
    boundary is not widened here.
    """
    if shape.venv_root is not None:
        return shape.venv_root / "bin" / "vesma"
    scripts = sysconfig.get_path("scripts", f"{os.name}_user")
    return Path(scripts) / "vesma" if scripts else None


def _user_cli() -> tuple[str, str, uc.InstallShape]:
    """The user-CLI leg's inputs; a refusing shape or a missing dist refuses."""
    detected = _detect_dist()
    if detected is None:
        raise RefusalError(
            "no pip-installed Vesma dist was found (source checkout?) — there is no "
            "user CLI to update",
            "update the integration pack with `vesma integration update` and the system "
            "profile with `sudo vesma system update`",
        )
    dist, installed = detected
    shape = uc._install_shape()
    refusal = uc._apply_refusal(shape)
    if refusal:
        marker, head = refusal[0]
        raise RefusalError(f"{_plain(marker)} {head}".strip(), *(text for _, text in refusal[1:]))
    return dist, installed, shape


def _integration_legs(compare_to: str) -> tuple[IntegrationLeg, ...]:
    """Every detected harness, verified AGAINST ``compare_to``.

    ``IntegrationManager.verify`` compares the deployed stamps with the
    version it was constructed for — constructing it with the version this
    run aims at answers exactly the gate's question ("will it be current?").
    """
    try:
        targets = load_targets().detected()
        manager = IntegrationManager(version=compare_to)
        legs: list[IntegrationLeg] = []
        for target in targets:
            result = manager.verify(target.name)
            stamps = [file.deployed_version for file in result.files if file.deployed_version]
            deployed = max(stamps, key=version_key) if stamps else None
            legs.append(
                IntegrationLeg(target.name, deployed, result.stale_count, result.missing_count)
            )
    except Exception as exc:
        raise RefusalError(f"the integration targets cannot be read: {exc}") from exc
    return tuple(legs)


def _packaged_hooks_dir() -> Path | None:
    """The packaged copy of the wrapper scripts — ``vesma/_zcode_hooks`` in a
    wheel install, the repo's ``contrib/zcode-hooks`` in a source checkout
    (the single source of truth; nothing is duplicated on disk)."""
    from importlib.resources import files

    packaged = files("vesma").joinpath(_HOOKS_PACKAGE_DIR)
    if packaged.is_dir():
        return Path(str(packaged))
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "contrib" / "zcode-hooks"
        if candidate.is_dir():
            return candidate
    return None


def _hooks_leg() -> HooksLeg:
    """The wrapper scripts against the packaged copy of the RUNNING version."""
    deployed_dir = _hooks_dir()
    if not deployed_dir.is_dir():
        # Absent means absent: the one-command flow never deploys the wrapper
        # (the runbook owns the wiring).
        return HooksLeg(False, False, (), (), ())
    packaged = _packaged_hooks_dir()
    if packaged is None:
        return HooksLeg(True, False, (), (), ())
    names = tuple(sorted(path.name for path in packaged.glob("*.py") if path.is_file()))
    differing: list[str] = []
    missing: list[str] = []
    for name in names:
        dest = deployed_dir / name
        try:
            if not dest.exists():
                missing.append(name)
            elif dest.read_bytes() != (packaged / name).read_bytes():
                differing.append(name)
        except OSError:
            differing.append(name)
    return HooksLeg(True, True, names, tuple(differing), tuple(missing))


def _cached_latest(dist: str) -> str | None:
    """The last answer ``check_for_update`` cached — READ-ONLY.

    ``check_for_update`` itself retries the network and writes a
    negative-cache row on failure; the plan (a dry-run above all) must
    change nothing, so the cache file is read through the module's own
    reader instead.
    """
    try:
        payload = updates._read_cache(updates.resolve_cache_path())
        info = updates._info_from_cache(payload, dist, "") if payload is not None else None
    except Exception:
        logger.debug("self-update: the update-check cache could not be read", exc_info=True)
        return None
    return info.latest if info is not None else None


def _resolve_target(dist: str) -> Target:
    """A fresh PyPI answer; on failure the last cached one (marked so); neither → refusal."""
    try:
        version = _fetch_latest(dist)
        source = "PyPI latest"
    except Exception as exc:
        cached = _cached_latest(dist)
        if cached is None:
            raise RefusalError(
                f"cannot reach PyPI for {dist} and no cached answer exists ({exc})",
                "check the network and re-run",
            ) from exc
        version, source = cached, "cached"
    if not _VERSION_RE.match(version):
        raise RefusalError(
            f"PyPI answered with a version this run refuses to use: {version!r}",
            "expected digits, letters and . + - only — the token enters a pip spec and a URL",
        )
    return Target(version, source)


def _inventory(
    scope: uc.Scope, target: Target, dist: str, installed: str, shape: uc.InstallShape
) -> Inventory:
    """Read every leg — read-only, nothing mutated."""
    moves = version_key(target.version) > version_key(installed)
    binary_version = target.version if moves else installed
    integrations = _integration_legs(binary_version)
    hooks = _hooks_leg()
    transport = _transport()
    system = _read_system(transport)
    service = _service_state(transport) if system.state == _INSTALLED else None
    health = (
        _observe_health(transport, system)
        if scope is uc.Scope.ALL
        else Health(None, None, "", _rest_url())
    )
    return Inventory(
        scope=scope,
        target=target,
        dist=dist,
        installed=installed,
        binary_version=binary_version,
        integrations=integrations,
        hooks=hooks,
        system=system,
        service=service,
        health=health,
        transport=transport,
        console_script=_console_script(shape),
    )


# ── the plan ─────────────────────────────────────────────────────────────────


def _user_cli_moves(inv: Inventory) -> bool:
    return version_key(inv.target.version) > version_key(inv.installed)


def _integration_planned(inv: Inventory) -> tuple[IntegrationLeg, ...]:
    return tuple(leg for leg in inv.integrations if leg.action != _OK)


def _hooks_stale(inv: Inventory) -> bool:
    return inv.hooks.present and bool(inv.hooks.stale)


def _system_leg_in_scope(inv: Inventory) -> bool:
    return inv.scope is uc.Scope.ALL and inv.system.state == _INSTALLED


def _system_planned(inv: Inventory) -> bool:
    return _system_leg_in_scope(inv) and inv.system.version != inv.binary_version


def _system_unreachable(inv: Inventory) -> bool:
    return inv.scope is uc.Scope.ALL and inv.system.state == _UNREACHABLE


def _plan_is_empty(inv: Inventory) -> bool:
    return not (
        _user_cli_moves(inv)
        or _integration_planned(inv)
        or _hooks_stale(inv)
        or _system_planned(inv)
        or _system_unreachable(inv)
    )


def _has_user_owned_leg(inv: Inventory) -> bool:
    return _user_cli_moves(inv) or bool(_integration_planned(inv)) or _hooks_stale(inv)


def _health_summary(inv: Inventory) -> str:
    if inv.scope is uc.Scope.USER:
        return "not checked (scope user)"
    if inv.system.state != _INSTALLED:
        return f"system profile {inv.system.state}"
    rest = _OK if inv.health.rest_ok else inv.health.rest_detail
    return f"service vesma {inv.service or 'unknown'}; REST /health {rest} — {inv.health.rest_url}"


def _user_cli_row(inv: Inventory) -> str:
    if _user_cli_moves(inv):
        return _ROW.format("user CLI", inv.installed, inv.target.version, "update")
    if version_key(inv.installed) > version_key(inv.target.version):
        action = f"keep {inv.installed} (newer than published latest)"
        return _ROW.format("user CLI", inv.installed, inv.target.version, action)
    return _ROW.format("user CLI", inv.installed, inv.installed, _OK)


def _system_rows(inv: Inventory) -> list[str]:
    system, service = inv.system, inv.service or "unknown"
    if system.state == _ABSENT:
        return [
            _ROW.format("system profile", "not installed", "—", "none"),
            _ROW.format("service vesma", "not installed", "—", "none"),
        ]
    if system.state == _UNREACHABLE:
        skipped = f"skipped ({system.detail or _UNREACHABLE})"
        return [
            _ROW.format("system profile", _UNREACHABLE, "—", skipped),
            _ROW.format("service vesma", _UNREACHABLE, "—", skipped),
        ]
    if inv.scope is uc.Scope.USER:
        skipped = "skipped (--scope user)"
        return [
            _ROW.format("system profile", system.version or "?", "—", skipped),
            _ROW.format("service vesma", service, "—", skipped),
        ]
    if not _system_planned(inv):
        return [
            _ROW.format("system profile", system.version or "?", inv.binary_version, _OK),
            _ROW.format("service vesma", service, "—", "none (profile unchanged)"),
        ]
    action = "update (sudo)"
    if system.components:
        action += f" — components: {', '.join(system.components)}"
    pre_existing = "" if inv.health.service_active else " — PRE-EXISTING"
    return [
        _ROW.format("system profile", system.version or "?", inv.binary_version, action),
        _ROW.format("service vesma", service, "restart", f"(sudo){pre_existing}"),
    ]


def _integration_rows(inv: Inventory) -> list[str]:
    rows = []
    target = f"v{inv.binary_version}"
    for leg in inv.integrations:
        if leg.action == _OK:
            current = target
        elif leg.deployed is None:
            current = "not deployed"
        else:
            current = f"stale (v{leg.deployed})"
        action = f"update — {leg.stale} stale, {leg.missing} missing" if leg.action != _OK else _OK
        rows.append(_ROW.format(f"integration {leg.name}", current, target, action))
    return rows


def _hooks_row(inv: Inventory) -> str:
    leg = inv.hooks
    if not leg.present:
        return _ROW.format("hooks wrapper", "not installed", "—", "none (directory absent)")
    if not leg.comparable:
        return _ROW.format(
            "hooks wrapper", "unknown", inv.binary_version, "packaged copy not found"
        )
    target = inv.binary_version
    if leg.stale:
        current = "stale (differs)" if leg.differing else "stale (missing)"
        action = f"refresh from package — {len(leg.stale)} of {len(leg.names)} files"
        return _ROW.format("hooks wrapper", current, target, action)
    if _user_cli_moves(inv):
        # Provisional by necessity: only the NEW binary knows whether its
        # package ships different scripts — it re-checks after the hand-over.
        action = f"re-check in {target} — refresh only if the scripts changed"
        return _ROW.format("hooks wrapper", "current", target, action)
    return _ROW.format("hooks wrapper", "current", target, _OK)


def _hooks_step_text(inv: Inventory) -> str:
    leg = inv.hooks
    if not leg.present or not leg.comparable:
        return ""
    if leg.stale:
        plural = "s" if len(leg.stale) != 1 else ""
        return f"refresh {len(leg.stale)} file{plural} — backup in the snapshot"
    if _user_cli_moves(inv):
        return f"re-check in {inv.binary_version} (refresh only if the scripts changed)"
    return ""


def _system_update_render(inv: Inventory) -> str:
    return inv.transport.render_elevated(str(inv.console_script or "<vesma>"), "system", "update")


def _service_restart_render(transport: Transport) -> str:
    return transport.render_elevated("systemctl", "restart", _system_paths()[3])


def _gate_names(inv: Inventory) -> list[str]:
    names = ["user-cli-version"]
    if _integration_planned(inv):
        names.append("integration")
    if inv.hooks.present and inv.hooks.comparable:
        names.append("hooks-wrapper")
    if _system_planned(inv):
        names += ["system-version", "service-active", f"REST /health {_REST_TIMES}"]
    return names


def _plan_steps(inv: Inventory) -> list[str]:
    steps: list[tuple[str, str]] = [("snapshot", _display(_snapshot_path()))]
    if _user_cli_moves(inv):
        steps.append(("user CLI", f"{inv.installed} → {inv.target.version}"))
        steps.append(("hand-over", f"continue in vesma {inv.target.version}"))
    planned = _integration_planned(inv)
    if planned:
        steps.append(("integration", "update: " + ", ".join(leg.name for leg in planned)))
    hooks_step = _hooks_step_text(inv)
    if hooks_step:
        steps.append(("hooks wrapper", hooks_step))
    if _system_planned(inv):
        steps.append(("system profile", _system_update_render(inv)))
        steps.append(("service", _service_restart_render(inv.transport)))
    steps.append(("gates", ", ".join(_gate_names(inv))))
    return [f"  {number}. {name:<21}{what}" for number, (name, what) in enumerate(steps, start=1)]


def _health_lines(inv: Inventory) -> list[str]:
    pre = " — PRE-EXISTING (not caused by this update)"
    service = (inv.service or "unknown") + ("" if inv.health.service_active else pre)
    rest = f"{_OK} — {inv.health.rest_url}" if inv.health.rest_ok else inv.health.rest_detail + pre
    return [
        "health before update",
        f"  {'service vesma':<19}{service}",
        f"  {'REST /health':<19}{rest}",
    ]


def _plan_lines(inv: Inventory, *, dry_run: bool, changelog: list[str]) -> list[str]:
    """The plan as plain lines — byte-stable for the same machine state."""
    lines = [
        f"vesma self-update — plan{' (dry-run)' if dry_run else ''}",
        f"target: {inv.target.version} ({inv.target.source})",
    ]
    if _plan_is_empty(inv):
        lines.append(f"everything is up to date (scope {inv.scope.value})")
        lines.append(f"health: {_health_summary(inv)}")
        return lines
    lines += ["", "inventory"]
    lines.append(_ROW.format("component", "current", "target", "action"))
    lines.append(_user_cli_row(inv))
    lines += _system_rows(inv)
    lines += _integration_rows(inv)
    lines.append(_hooks_row(inv))
    if _system_leg_in_scope(inv):
        lines += ["", *_health_lines(inv)]
    if _system_planned(inv):
        lines += [
            "",
            "elevation",
            f"  {_system_update_render(inv)}",
            f"  transport: {inv.transport.label}",
        ]
        if dry_run:
            lines.append("  (not probed in dry-run)")
    if _system_unreachable(inv):
        lines += [
            "",
            "note: the system profile is "
            f"{inv.system.detail or _UNREACHABLE} — scope all cannot update it from here",
        ]
    if _user_cli_moves(inv):
        lines += [
            "",
            f"changes {inv.installed} → {inv.target.version} (CHANGELOG @ v{inv.target.version})",
            *(f"  {line}" if line else "" for line in changelog),
        ]
    lines += ["", "steps (in order)", *_plan_steps(inv)]
    lines.append("rollback: vesma self-update rollback (automatic when any gate degrades)")
    return lines


# ── CHANGELOG excerpt (DATA: printed sanitized, never executed, never stored) ──


def _split_changelog(text: str) -> list[tuple[str, list[str]]]:
    """``(version, lines)`` per ``## [X]`` section, newest first."""
    sections: list[tuple[str, list[str]]] = []
    current: list[str] | None = None
    for raw_line in _clean(text).splitlines():
        heading = _CHANGELOG_HEADING_RE.match(raw_line)
        if heading is not None:
            current = [raw_line.rstrip()]
            sections.append((heading.group("version"), current))
        elif raw_line.startswith("## "):
            current = None  # a section without a version (Unreleased, notes)
        elif current is not None:
            current.append(raw_line.rstrip())
    stripped = []
    for version, body in sections:
        while body and not body[-1]:
            body.pop()
        stripped.append((version, body))
    return stripped


def changelog_excerpt(text: str, *, from_version: str, to_version: str) -> list[str]:
    """The ``## [X]`` sections with ``from < X <= to``, oldest first, ≤ 80 lines.

    Whatever does not fit is replaced by ONE pointer line — the newest
    sections win.
    """
    low, high = version_key(from_version), version_key(to_version)
    # Release sections only: a release starts with a digit, so ``##
    # [Unreleased]`` drops out (its non-numeric key would otherwise sort
    # ABOVE every release).
    chosen = [
        (v, body)
        for v, body in _split_changelog(text)
        if v[0].isdigit() and low < version_key(v) <= high
    ]
    # One line always stays for the pointer, so a cut never exceeds the cap.
    budget = _CHANGELOG_MAX_LINES - 1
    kept: list[list[str]] = []
    used = 0
    for _version, body in chosen:  # newest first: the newest sections win
        need = len(body) + (1 if kept else 0)  # + the blank line between sections
        if used + need > budget:
            break
        kept.append(body)
        used += need
    if not kept:  # the newest section alone is longer than the budget
        kept = [chosen[0][1][:budget]]
    kept.reverse()  # printed oldest first
    lines: list[str] = []
    for index, body in enumerate(kept):
        if index:
            lines.append("")
        lines += body
    if len(kept) < len(chosen):
        lines.append("… more in the full changelog")
    return lines[:_CHANGELOG_MAX_LINES]


def _changelog_lines(from_version: str, to_version: str) -> list[str]:
    """The excerpt for the plan — or the one fallback line when unavailable."""
    if not _VERSION_RE.match(to_version):
        # Rejected BEFORE any request: the token would enter the URL.
        return [f"changelog excerpt unavailable (version {to_version!r} is not a safe tag token)"]
    try:
        text = _fetch_changelog(_CHANGELOG_URL.format(version=to_version))
    except Exception as exc:
        reason = _clean(str(exc)) or type(exc).__name__
        return [f"changelog excerpt unavailable ({reason})"]
    return changelog_excerpt(text, from_version=from_version, to_version=to_version) or [
        "changelog excerpt unavailable (no section in range)"
    ]


# ── elevation ────────────────────────────────────────────────────────────────


def _elevation_preflight(transport: Transport) -> None:
    """Prove elevation BEFORE the first mutation — a refusal touches nothing.

    ``sudo -n true`` through the transport. Interactive on a host: on
    refusal ONE retry with the password (the prompt needs the inherited
    terminal). Inside a container only ``-n`` exists.
    """
    if not transport.reachable:
        raise RefusalError(
            f"the system profile is {transport.detail or 'not reachable'} — scope all "
            "cannot update it from here",
            "re-run with --scope user to update only what your user owns (never elevates),",
            "or run `vesma self-update` on the HOST in a terminal.",
        )
    probe = _capture(transport.argv(_SUDO, "-n", "true"), timeout=_PROBE_TIMEOUT_S)
    if _proc_ok(probe):
        return
    detail = _proc_tail(probe)
    in_container = uc._distrobox_context()[0]
    if uc._stdin_is_tty() and not in_container:
        if _run_inherit(transport.argv(_SUDO, "true")) == 0:
            return
        detail = "the password prompt was cancelled or failed"
    hints = ["re-run with --scope user to update only what your user owns (never elevates),"]
    hints.append(
        "or run `vesma self-update` on the HOST in a terminal — inside a container only "
        "passwordless sudo (sudo -n) is possible."
        if in_container
        else "or run `vesma self-update` on the HOST in a terminal — sudo asks for the "
        "password there."
    )
    raise RefusalError(
        f"elevation is not available ({transport.render_elevated('true')} → {detail}) — "
        "nothing was changed",
        *hints,
    )


def _system_in_play(snap: Snapshot) -> bool:
    """The system leg is in scope and the update moves it."""
    return (
        snap.scope is uc.Scope.ALL
        and snap.to_system is not None
        and snap.to_system != snap.from_system
    )


# ── hooks wrapper operations ─────────────────────────────────────────────────


def _atomic_copy(source: Path, dest: Path, mode: int) -> None:
    """Same-directory tmp file + ``os.replace``.

    A hook that is executing right now keeps its old inode: the swap is
    never observable as a half-written script.
    """
    tmp = dest.with_name(f".{dest.name}.vesma-tmp")
    try:
        shutil.copyfile(source, tmp)
        os.chmod(tmp, mode)
        os.replace(tmp, dest)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _script_mode(*candidates: Path) -> int:
    """Keep the deployed file's mode (the runbook installs 0755); a new file
    takes the packaged copy's."""
    for path in candidates:
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            continue
        if mode:
            return mode
    return 0o755


def _hooks_backup(names: tuple[str, ...]) -> tuple[str, ...]:
    """Copy every existing stale wrapper file into the snapshot's backup dir.

    Returns the names backed up NOW. An existing backup is never
    overwritten: on a resume the FIRST bytes — the pre-update ones — win.
    """
    if not names:
        return ()
    backup_dir = _hooks_backup_dir()
    ensure_private_dir(backup_dir)
    backed: list[str] = []
    for name in names:
        source, backup = _hooks_dir() / name, backup_dir / name
        if source.exists() and not backup.exists():
            _atomic_copy(source, backup, 0o600)
            backed.append(name)
    return tuple(backed)


def _hooks_replace(names: tuple[str, ...]) -> None:
    """Swap every stale wrapper file for the packaged copy, atomically."""
    packaged = _packaged_hooks_dir()
    if packaged is None:
        raise StepFailureError("the packaged copy of the hook scripts was not found")
    for name in names:
        source, dest = packaged / name, _hooks_dir() / name
        _atomic_copy(source, dest, _script_mode(dest, source))


def _hooks_restore(names: tuple[str, ...]) -> None:
    """Put the backed-up wrapper files back, atomically."""
    for name in names:
        backup, dest = _hooks_backup_dir() / name, _hooks_dir() / name
        if not backup.exists():
            raise StepFailureError(f"the backup of {name} is missing ({_display(backup)})")
        _atomic_copy(backup, dest, _script_mode(dest, backup))


def _hooks_identical(pairs: list[tuple[Path, Path]]) -> tuple[bool, str]:
    """``(all byte-equal?, detail)`` over ``(expected, deployed)`` pairs."""
    try:
        differing = [
            dest.name for source, dest in pairs if dest.read_bytes() != source.read_bytes()
        ]
    except OSError:
        return False, "a wrapper file could not be read"
    detail = f"{len(pairs) - len(differing)} of {len(pairs)} files identical"
    return not differing, detail + (f" — differs: {', '.join(differing)}" if differing else "")


# ── gates ────────────────────────────────────────────────────────────────────


def _state(ok: bool, *, required: bool) -> str:
    if ok:
        return _OK
    return _FAILED if required else _PRE_EXISTING


def _gate(
    name: str, leg: str, expected: str, ok: bool, observed: str, *, required: bool = True
) -> Gate:
    return Gate(name, leg, expected, observed, _state(ok, required=required))


def _rest_three(*, wait: bool) -> tuple[bool, str]:
    """Three consecutive HTTP 200 — the REST gate.

    With ``wait`` the probes spread over the attempt budget (a restarted
    service needs time to come up); without it three probes run back to back
    and whatever they see is the verdict — the gate was already red before
    the update, so nothing is waited for.
    """
    streak, last = 0, "no answer"
    attempts = _HEALTH_ATTEMPTS if wait else _REST_STREAK
    for attempt in range(attempts):
        status = _http_status(_rest_url())
        last = _rest_detail(status)
        streak = streak + 1 if status == 200 else 0
        if streak == _REST_STREAK:
            return True, f"200 {_REST_TIMES}"
        if wait and attempt < attempts - 1:
            _sleep(_HEALTH_INTERVAL_S)
    return False, f"{last} ({streak} of {_REST_STREAK} in a row)"


def _wait_service_active(transport: Transport, *, wait: bool) -> tuple[bool, str]:
    """Poll ``is-active`` until the unit is up — or once, when waiting is pointless."""
    attempts = _HEALTH_ATTEMPTS if wait else 1
    state = _service_state(transport)
    for _ in range(1, attempts):
        if state == "active":
            break
        _sleep(_HEALTH_INTERVAL_S)
        state = _service_state(transport)
    return state == "active", state or "unknown"


def _integration_observed(name: str, compare_to: str) -> tuple[bool, str]:
    try:
        result = IntegrationManager(version=compare_to).verify(name)
    except Exception as exc:
        return False, f"{name}: verify failed ({exc})"
    observed = f"{name}: {result.stale_count} stale, {result.missing_count} missing"
    return result.stale_count == 0 and result.missing_count == 0, observed


def _hooks_gate(snap: Snapshot, *, forward: bool) -> Gate | None:
    if forward:
        leg = _hooks_leg()
        packaged = _packaged_hooks_dir() if leg.comparable else None
        if packaged is None:
            return None  # no wrapper directory, or nothing to compare against
        ok, observed = _hooks_identical(
            [(packaged / name, _hooks_dir() / name) for name in leg.names]
        )
        return _gate(
            "hooks-wrapper",
            "hooks wrapper",
            f"{len(leg.names)} of {len(leg.names)} files identical",
            ok,
            observed,
        )
    if not snap.hooks_backup:
        return None
    ok, observed = _hooks_identical(
        [(_hooks_backup_dir() / name, _hooks_dir() / name) for name in snap.hooks_backup]
    )
    return _gate(
        "hooks-wrapper", "hooks wrapper", "every restored file equals its backup", ok, observed
    )


def _system_target(snap: Snapshot, *, expecting: str) -> str | None:
    """The version the system leg must report when the run ends.

    Forward: ``to.system``. Back: ``from.system`` — except after a mixed
    start, where the profile stood on a revision of its own: only a
    ``from.user_cli`` binary exists to rebuild it, so that is where the leg
    returns (the limitation the rollback plan prints).
    """
    if expecting == "to":
        return snap.to_system
    if snap.from_system is None:
        return None
    return snap.from_system if snap.from_system == snap.from_user_cli else snap.from_user_cli


def _evaluate_gates(
    snap: Snapshot, *, expecting: str, standing: Standing | None = None
) -> list[Gate]:
    """The gates, with the degradation rule built in.

    A health gate that was ALREADY red before the update never fails the
    run — it reports ``PRE-EXISTING``. Version and content gates must
    converge on the expected state, always. A rollback passes its
    :class:`Standing`: a leg the update never moved is not gated.
    """
    forward = expecting == "to"
    user_cli = snap.to_user_cli if forward else snap.from_user_cli
    ok, observed = _reports_version([snap.binary, "--version"], user_cli)
    gates = [_gate("user-cli-version", "user CLI", user_cli, ok, observed)]
    pack_version = _running_version()
    for name in snap.to_integration:
        if standing is not None and not standing.pack_moved(snap, name):
            continue
        ok, observed = _integration_observed(name, pack_version)
        gates.append(
            _gate("integration", f"integration {name}", f"{name}: 0 stale, 0 missing", ok, observed)
        )
    hooks_gate = _hooks_gate(snap, forward=forward)
    if hooks_gate is not None:
        gates.append(hooks_gate)
    system_target = (
        standing.system_target(snap)
        if standing is not None
        else _system_target(snap, expecting=expecting)
    )
    if _system_in_play(snap) and system_target is not None:
        transport = _transport()
        system_binary = _system_paths()[2]
        ok, observed = _reports_version(
            transport.argv(str(system_binary), "--version"), system_target
        )
        gates.append(_gate("system-version", "system profile", system_target, ok, observed))
        # Degradation rule: a gate that was green before the update must be
        # green after it; one that was already red is PRE-EXISTING.
        service_was_green = snap.health_before.service_active is not False
        ok, observed = _wait_service_active(transport, wait=service_was_green)
        gates.append(
            _gate(
                "service-active",
                "service vesma",
                "active",
                ok,
                observed,
                required=service_was_green,
            )
        )
        rest_was_green = snap.health_before.rest_ok is not False
        ok, observed = _rest_three(wait=rest_was_green)
        gates.append(
            _gate(
                "REST /health",
                "service vesma",
                f"200 {_REST_TIMES}",
                ok,
                observed,
                required=rest_was_green,
            )
        )
    return gates


def _degraded(gates: list[Gate]) -> list[Gate]:
    return [gate for gate in gates if gate.state == _FAILED]


def _failure_reason(gates: list[Gate]) -> str:
    return "a gate degraded after the update: " + "; ".join(
        f"{gate.name} — expected {gate.expected}, got {gate.observed}" for gate in _degraded(gates)
    )


def _print_gates(gates: list[Gate]) -> None:
    lines = ["gates"]
    for gate in gates:
        if gate.state == _OK:
            lines.append(f"  {gate.name:<21}{_OK} — {gate.observed}")
        elif gate.state == _PRE_EXISTING:
            lines.append(
                f"  {gate.name:<21}PRE-EXISTING — {gate.observed} "
                "(already red before the update; not caused by it)"
            )
        else:
            lines.append(f"  {gate.name:<21}FAILED — expected {gate.expected}, got {gate.observed}")
    _say("\n".join(lines))


# ── the update, step by step ─────────────────────────────────────────────────


def _new_snapshot(inv: Inventory) -> Snapshot:
    """The snapshot as written BEFORE the first mutation."""
    now = _now()
    in_scope = inv.scope is uc.Scope.ALL and inv.system.state == _INSTALLED
    planned = _integration_planned(inv)
    hooks = inv.hooks
    from_hooks = (
        _ABSENT
        if not hooks.present
        else "differs"
        if hooks.differing
        else "missing"
        if hooks.missing
        else "current"
    )
    return Snapshot(
        status=Status.PLANNED,
        confirmed=True,
        scope=inv.scope,
        created_at=now,
        updated_at=now,
        from_user_cli=inv.installed,
        from_system=inv.system.version if in_scope else None,
        from_system_components=inv.system.components if in_scope else (),
        from_integration={
            leg.name: f"v{leg.deployed}" if leg.deployed else None for leg in planned
        },
        from_hooks=from_hooks,
        # the version the binary has after its step — the target only when
        # the user CLI moves (a local build ahead of PyPI stays what it is)
        to_user_cli=inv.binary_version,
        to_system=inv.binary_version if in_scope else None,
        to_integration={leg.name: f"v{inv.binary_version}" for leg in planned},
        binary=str(inv.console_script),
        steps=(),
        failure=None,
        hooks_backup=(),
        health_before=HealthBaseline(
            service_active=inv.health.service_active if in_scope else None,
            rest_ok=inv.health.rest_ok if in_scope else None,
        ),
    )


def _supervise(ctx: _Run, snap: Snapshot, *, preflight: bool) -> int:
    """The supervisor's own steps: the user-CLI pin, the start gate, the hand-over.

    The supervisor is the OLD code. Once the disk differs from what it has
    in memory it never runs another apply step itself: it waits for the
    child and then reports — or rolls back in-process, because the pin
    back makes its code equal the disk again.
    """
    if preflight and _system_in_play(snap):
        _elevation_preflight(_transport())
    if snap.to_user_cli != snap.from_user_cli:
        pin = uc.pin_user_cli(Console(), snap.to_user_cli, verbose=ctx.verbose)
        if pin.refused or pin.rc != 0:
            _record(
                snap.with_step("user_cli", _FAILED),
                status=Status.FAILED,
                failure=f"the user CLI leg did not complete (pip rc {pin.rc}) — "
                "nothing else was touched",
            )
            return EXIT_REFUSED
        if not pin.reconciled:
            # pip succeeded: the engine is upgraded, its service manifests are
            # not. The remediation was printed; the rest of the plan resumes.
            _record(
                snap.with_step("user_cli", "done"),
                status=Status.USER_CLI_APPLIED,
                failure="service manifest reconciliation failed — run `vesma service install`, "
                "then re-run to continue the update",
            )
            return EXIT_REFUSED
    # The user CLI does not move (a local build ahead of PyPI): no pip run at
    # all — the target may not even exist on PyPI.
    snap = snap.with_step("user_cli", "done")
    ok, observed = _reports_version([snap.binary, "--version"], snap.to_user_cli)
    if not ok:
        # The start gate: a binary that does not report the version the rest
        # of the run counts on is broken — roll back BEFORE any child is
        # spawned.
        reason = (
            f"start gate failed — {snap.binary} --version does not report {snap.to_user_cli} "
            f"({observed})"
        )
        if snap.to_user_cli == snap.from_user_cli:
            # No version change, no hand-over, no step applied: nothing to undo.
            _say(f"FAILED — {reason} — nothing was changed")
            _record(snap.with_step("user_cli", _FAILED), status=Status.FAILED, failure=reason)
            return EXIT_REFUSED
        _say(f"FAILED — {reason}")
        return _auto_rollback(ctx, snap, reason)
    snap = _record(snap, status=Status.USER_CLI_APPLIED)
    if snap.to_user_cli == snap.from_user_cli:
        return _apply_remaining(ctx, snap)  # the version did not change — no hand-over
    _say(f"hand-over — continuing in vesma {snap.to_user_cli}")
    argv = [snap.binary, "self-update", "--yes"]
    if snap.scope is uc.Scope.USER:
        argv += ["--scope", "user"]
    if ctx.verbose:  # the operator's choice survives the process boundary
        argv.append("--verbose")
    code = _spawn_child(argv, lock_fd=ctx.lock.fd)
    after = _load_snapshot()
    if after is not None and after.status is Status.APPLIED:
        if code != 0:
            _say(
                f"note: the hand-over child exited with code {code} after recording the "
                "update as applied"
            )
        return EXIT_OK
    reason = (after.failure if after is not None else None) or (
        f"the hand-over child exited with code {code} before recording an outcome"
    )
    return _auto_rollback(ctx, after or snap, reason)


def _integration_update(name: str) -> tuple[int, int]:
    """``IntegrationManager.update`` — the pack re-deployed, no MCP leg."""
    result = IntegrationManager(version=_running_version()).update(name)
    return result.deployed_count, result.skipped_count


def _apply_remaining(ctx: _Run, snap: Snapshot) -> int:
    """Steps 5 to 9, in the process whose code equals the disk.

    That is the hand-over child, or the same process when the user-CLI
    version did not change. A supervised child never rolls back by itself:
    it records ``failed`` and exits, the supervisor owns the rollback.
    """
    _say(f"applying — vesma {_running_version()}")
    try:
        snap = _step_integration(snap)
        snap = _step_hooks(snap)
        if _system_in_play(snap):
            snap = _step_system(snap)
            snap = _step_service(snap)
    except StepFailureError as exc:
        return _apply_failed(ctx, _record(snap, status=Status.FAILED, failure=str(exc)), str(exc))
    gates = _evaluate_gates(snap, expecting="to")
    _print_gates(gates)
    if _degraded(gates):
        reason = _failure_reason(gates)
        return _apply_failed(ctx, _record(snap, status=Status.FAILED, failure=reason), reason)
    snap = _record(snap, status=Status.APPLIED)
    _say(f"done — every required gate is green ({snap.from_user_cli} → {snap.to_user_cli})")
    for gate in gates:
        if gate.state == _PRE_EXISTING:
            _say(f"  PRE-EXISTING: {gate.name} — {gate.observed}; already red before the update")
    _say(
        f"snapshot: {_display(_snapshot_path())} (status: applied) — kept for "
        "`vesma self-update rollback`"
    )
    if snap.to_user_cli != snap.from_user_cli:
        _say("restart clients (MCP/serve) to pick up the new version")
    return EXIT_OK


def _apply_failed(ctx: _Run, snap: Snapshot, reason: str) -> int:
    """A failed apply: the supervisor's child reports, a lone process rolls back."""
    if ctx.supervised:
        _say(f"FAILED — {reason}")
        return EXIT_REFUSED
    return _auto_rollback(ctx, snap, reason)


def _step_integration(snap: Snapshot) -> Snapshot:
    for name in snap.to_integration:
        target = load_targets().get(name)
        if target is None or not target.is_detected():
            _say(f"  integration          {name} skipped — the harness is no longer detected")
            continue
        try:
            updated, skipped = _integration_update(name)
        except Exception as exc:
            raise StepFailureError(
                f"the integration pack could not be updated for {name}: {exc}"
            ) from exc
        _say(f"  integration          {name} ok — {updated} updated, {skipped} skipped")
    return _record(snap.with_step("integration", "done")) if snap.to_integration else snap


def _step_hooks(snap: Snapshot) -> Snapshot:
    leg = _hooks_leg()
    if not leg.present or not leg.comparable:
        return snap
    if not leg.stale:
        _say("  hooks wrapper        current — nothing to refresh")
        return snap
    try:
        backed = _hooks_backup(leg.stale)
        if backed:
            # Recorded BEFORE the first replacement: a crash in between must
            # still find every backup listed.
            merged = tuple(sorted({*snap.hooks_backup, *backed}))
            snap = _record(dataclasses.replace(snap, hooks_backup=merged))
        _hooks_replace(leg.stale)
    except (OSError, StepFailureError) as exc:
        raise StepFailureError(f"the hooks wrapper could not be refreshed: {exc}") from exc
    _say(
        f"  hooks wrapper        refreshed {len(leg.stale)} of {len(leg.names)} files — "
        f"{len(snap.hooks_backup)} in the backup"
    )
    return _record(snap.with_step("hooks_wrapper", "done"))


def _step_system(snap: Snapshot) -> Snapshot:
    transport = _transport()
    if not transport.reachable:
        raise StepFailureError(
            f"the system profile is {transport.detail or _UNREACHABLE} — "
            "the system leg was not touched"
        )
    argv = transport.elevated(snap.binary, "system", "update")
    proc = _capture(argv, timeout=_SYSTEM_UPDATE_TIMEOUT_S)
    if not _proc_ok(proc):
        # `vesma system update` refuses BEFORE any action on drift (DR-17)
        # and swaps back on its own gate failure: the leg stands where it
        # did. The rollback reads the leg again instead of trusting this.
        raise StepFailureError(
            f"`{' '.join(argv)}` refused or failed ({_proc_tail(proc)}) — the system leg "
            "was not changed by this step"
        )
    _say("  system profile       updated")
    for line in _clean(proc.stdout if proc is not None else "").splitlines():
        if line.strip():
            _say(f"    {line}")
    return _record(snap.with_step("system", "done"))


def _step_service(snap: Snapshot) -> Snapshot:
    transport = _transport()
    proc = _capture(
        transport.elevated("systemctl", "restart", _system_paths()[3]),
        timeout=_RESTART_TIMEOUT_S,
    )
    if not _proc_ok(proc):
        raise StepFailureError(f"the service restart failed ({_proc_tail(proc)})")
    _say("  service              restart issued")
    return _record(snap.with_step("service", "done"))


def _auto_rollback(ctx: _Run, snap: Snapshot, reason: str) -> int:
    _say(f"the update FAILED — {reason}")
    _say("rolling back automatically")
    return _rollback_drive(
        ctx, dataclasses.replace(snap, failure=reason), rolled_back_code=EXIT_ROLLED_BACK
    )


# ── the rollback ─────────────────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class Standing:
    """What a rollback found on disk — the legs it really has to move.

    A leg that still stands where it did before the update is never touched
    by a rollback, whatever happened to the others (a start-gate failure
    moved nothing). Read once per rollback: the preconditions, the plan, the
    pre-flight and the gates all answer from it.
    """

    #: ``None`` — the system leg is not part of this update.
    system_now: SystemLeg | None
    system_moved: bool
    #: harness → its deployed stamp now (without the ``v``; no stamp → ``None``)
    packs_now: dict[str, str | None]

    def pack_moved(self, snap: Snapshot, name: str) -> bool:
        before = snap.from_integration.get(name)
        return self.packs_now.get(name) != (before.removeprefix("v") if before else None)

    def system_target(self, snap: Snapshot) -> str | None:
        """Where the system leg must stand once the rollback is over."""
        if snap.from_system is None:
            return None
        return _system_target(snap, expecting="from") if self.system_moved else snap.from_system

    def system_rebuilds(self, snap: Snapshot) -> bool:
        target = self.system_target(snap)
        now = self.system_now
        return now is not None and target is not None and now.version != target


def _standing(snap: Snapshot) -> Standing:
    """Read every leg the rollback may have to move — read-only."""
    system_now: SystemLeg | None = None
    system_moved = False
    if _system_in_play(snap):
        system_now = _read_system(_transport())
        system_moved = system_now.version != snap.from_system
    deployed = {leg.name: leg.deployed for leg in _integration_legs(_running_version())}
    return Standing(
        system_now=system_now,
        system_moved=system_moved,
        packs_now={name: deployed.get(name) for name in snap.to_integration},
    )


def _pin_back(ctx: _Run, snap: Snapshot) -> tuple[bool, str]:
    """Pin the user CLI back to ``from`` and prove it (the same start gate)."""
    pin = uc.pin_user_cli(Console(), snap.from_user_cli, verbose=ctx.verbose)
    if pin.refused or pin.rc != 0:
        return False, f"pip could not pin the user CLI back to {snap.from_user_cli} (rc {pin.rc})"
    ok, observed = _reports_version([snap.binary, "--version"], snap.from_user_cli)
    if ok:
        return True, observed
    return False, f"{snap.binary} --version does not report {snap.from_user_cli} ({observed})"


def _rollback_drive(ctx: _Run, snap: Snapshot, *, rolled_back_code: int) -> int:
    """Roll the installation back to the snapshot's ``from`` state.

    Order: user CLI pin → hand-over when the version changes → integration →
    hooks from the backup → ``system update`` from the OLD binary → restart →
    gates expecting the ``from`` versions.
    """
    snap = _record(snap, status=Status.ROLLING_BACK)
    moved = snap.to_user_cli != snap.from_user_cli
    running = _running_version()
    if running == snap.to_user_cli and moved:
        # This process IS the new code: pin back, prove it, hand over to the
        # old binary — which resumes THIS snapshot in its own right.
        ok, observed = _pin_back(ctx, snap)
        if not ok:
            return _incomplete(ctx, snap, [("user CLI", observed)])
        _say(f"hand-over — continuing in vesma {snap.from_user_cli}")
        argv = [snap.binary, "self-update", "--yes"]
        if ctx.verbose:  # the operator's choice survives the process boundary
            argv.append("--verbose")
        _spawn_child(argv, lock_fd=ctx.lock.fd)
        after = _load_snapshot() or snap
        if after.status is Status.ROLLED_BACK:
            return rolled_back_code
        if after.status is Status.ROLLBACK_FAILED:
            return EXIT_ROLLBACK_INCOMPLETE  # the child printed the report
        return _incomplete(
            ctx, after, [("rollback", "the hand-over child ended without recording a verdict")]
        )
    if running != snap.from_user_cli:
        # Unreachable behind _rollback_refusals — kept as the last line of
        # defence: a process whose code is neither the old nor the new one
        # must not run a single rollback step.
        return _incomplete(
            ctx,
            snap,
            [
                (
                    "user CLI",
                    f"stands at {running} — neither {snap.from_user_cli} nor {snap.to_user_cli}",
                )
            ],
        )
    return _rollback_here(ctx, snap, rolled_back_code=rolled_back_code)


def _rollback_here(ctx: _Run, snap: Snapshot, *, rolled_back_code: int) -> int:
    """The rollback legs, in-process — this code equals the disk again."""
    standing = _standing(snap)
    if snap.to_user_cli != snap.from_user_cli:
        # The old code is in memory; the disk may still carry the new one
        # (the start-gate failure) — pin back unless it is already back.
        already, _observed = _reports_version([snap.binary, "--version"], snap.from_user_cli)
        if not already:
            ok, observed = _pin_back(ctx, snap)
            if not ok:
                return _incomplete(ctx, snap, [("user CLI", observed)])
    _say(f"  user CLI             {snap.from_user_cli}")
    problems: list[tuple[str, str]] = []
    for name in snap.to_integration:
        leg = f"integration {name}"
        before = snap.from_integration.get(name)
        if not standing.pack_moved(snap, name):
            _say(f"  {leg:<21}{before or 'not deployed'} (never moved)")
            continue
        target = load_targets().get(name)
        if target is None or not target.is_detected():
            _say(f"  {leg:<21}not restored — the harness is no longer detected")
            continue
        try:
            _integration_update(name)
            _say(f"  {leg:<21}back to v{_running_version()}")
        except Exception as exc:
            problems.append((leg, str(exc)))
    if snap.hooks_backup:
        try:
            _hooks_restore(snap.hooks_backup)
            _say(f"  hooks wrapper        {len(snap.hooks_backup)} restored from the backup")
        except (OSError, StepFailureError) as exc:
            problems.append(("hooks wrapper", str(exc)))
    if standing.system_now is not None:
        transport = _transport()
        now, expected = standing.system_now, standing.system_target(snap)
        if not standing.system_moved:
            _say(f"  system profile       {now.version} (never moved)")
        elif not standing.system_rebuilds(snap):
            _say(f"  system profile       {expected} (already back)")
        else:
            if expected != snap.from_system:
                # The contract's stated limitation: no binary of the leg's own
                # earlier revision exists to rebuild it.
                _say(
                    f"  system profile       back to {expected}, not to {snap.from_system} where "
                    f"it stood before the update — only a vesma {snap.from_user_cli} binary "
                    "exists to rebuild it"
                )
            if not transport.reachable:
                problems.append(
                    (
                        "system profile",
                        f"{transport.detail or _UNREACHABLE} — it cannot be rebuilt from here",
                    )
                )
            else:
                try:
                    _elevation_preflight(transport)
                    _system_update(transport, snap.binary)
                    _say(f"  system profile       {now.version} → {expected}")
                    _service_restart(transport)
                    _say("  service              restart issued")
                except (RefusalError, StepFailureError) as exc:
                    problems.append(("system profile", str(exc)))
    gates = _evaluate_gates(snap, expecting="from", standing=standing)
    _print_gates(gates)
    problems += [
        (gate.leg, f"expected {gate.expected}, got {gate.observed}") for gate in _degraded(gates)
    ]
    if problems:
        return _incomplete(ctx, snap, problems)
    snap = _record(snap, status=Status.ROLLED_BACK)
    _say(f"rolled back — the installation is at {snap.from_user_cli} again")
    if snap.failure:
        _say(f"  reason: {snap.failure}")
    _say(f"  snapshot: {_display(_snapshot_path())} (status: rolled_back)")
    return rolled_back_code


def _system_update(transport: Transport, binary: str) -> None:
    proc = _capture(
        transport.elevated(binary, "system", "update"), timeout=_SYSTEM_UPDATE_TIMEOUT_S
    )
    if not _proc_ok(proc):
        raise StepFailureError(f"`system update` refused or failed ({_proc_tail(proc)})")


def _service_restart(transport: Transport) -> None:
    proc = _capture(
        transport.elevated("systemctl", "restart", _system_paths()[3]),
        timeout=_RESTART_TIMEOUT_S,
    )
    if not _proc_ok(proc):
        raise StepFailureError(f"the service restart failed ({_proc_tail(proc)})")


def _manual_commands(snap: Snapshot, legs: list[str]) -> list[str]:
    """The exact commands for every leg that does not stand where it should."""
    transport = _transport()
    shape = uc._install_shape()
    commands: list[str] = []
    for leg in dict.fromkeys(legs):  # one entry per leg, in table order
        if leg == "user CLI":
            dist = (_detect_dist() or ("vesma", ""))[0]
            commands.append(
                shlex.join(
                    uc._build_pip_cmd(
                        dist, snap.from_user_cli, True, user_site=shape.kind == uc.USER_SITE
                    )
                )
            )
        elif leg.startswith("integration "):
            commands.append(f"vesma integration update --target {leg.removeprefix('integration ')}")
        elif leg == "hooks wrapper":
            commands += [
                shlex.join(["cp", "-p", str(_hooks_backup_dir() / name), str(_hooks_dir() / name)])
                for name in snap.hooks_backup
            ]
        elif leg == "system profile":
            commands.append(transport.render_elevated(snap.binary, "system", "update"))
        elif leg == "service vesma":
            commands.append(transport.render_elevated("systemctl", "restart", _system_paths()[3]))
    return commands


def _incomplete(ctx: _Run, snap: Snapshot, problems: list[tuple[str, str]]) -> int:
    """ROLLBACK INCOMPLETE: the leg table, the exact manual commands, exit 3."""
    _record(
        snap,
        status=Status.ROLLBACK_FAILED,
        failure="; ".join(f"{leg}: {detail}" for leg, detail in problems),
    )
    lines = [
        "ROLLBACK INCOMPLETE — the installation is in a mixed state and needs attention",
        f"  {'leg':<19}stands at",
        *(f"  {leg:<19}{detail}" for leg, detail in problems),
        "  manual commands:",
        *(f"    {command}" for command in _manual_commands(snap, [leg for leg, _ in problems])),
        "  then re-run `vesma self-update rollback` — it resumes from the snapshot",
        f"  snapshot: {_display(_snapshot_path())} (status: rollback_failed)",
    ]
    _say("\n".join(lines))
    return EXIT_ROLLBACK_INCOMPLETE


def _rollback_refusals(snap: Snapshot, standing: Standing) -> None:
    """The rollback's preconditions — checked before anything is printed as a plan.

    A rollback only moves a leg that stands on one of its recorded versions:
    the one before the update, the one after it, or the one the rollback
    brings it to. Anything else is an installation that changed by other
    means and must be looked at, not moved blindly.
    """
    only = "the rollback only moves a leg that stands on one of its recorded versions"
    running = _running_version()
    if running not in (snap.from_user_cli, snap.to_user_cli):
        raise RefusalError(
            f"the user CLI stands at {running} — neither {snap.to_user_cli} (after the update) "
            f"nor {snap.from_user_cli} (before it)",
            f"{only}; move it by hand first (`vesma self-update apply --to VERSION`)",
        )
    now = standing.system_now
    if now is not None:
        target = standing.system_target(snap)
        if now.state == _INSTALLED and now.version not in (
            snap.from_system,
            snap.to_system,
            target,
        ):
            raise RefusalError(
                f"the system profile stands at {now.version} — neither {snap.to_system} (after "
                f"the update) nor {target} (where the rollback brings it)",
                only,
            )
        if standing.system_rebuilds(snap) and not _transport().reachable:
            raise RefusalError(
                f"the system profile is {_transport().detail or _UNREACHABLE} — the rollback "
                "cannot rebuild it from here",
                "run `vesma self-update rollback` on the HOST (in a terminal)",
            )
    back = f"v{snap.from_user_cli}"
    for name in snap.to_integration:
        if not standing.pack_moved(snap, name):
            continue
        stamp = standing.packs_now.get(name)
        if stamp is not None and f"v{stamp}" not in (snap.to_integration.get(name), back):
            raise RefusalError(
                f"the integration pack for {name} stands at v{stamp} — neither "
                f"{snap.to_integration.get(name)} (after the update) nor {back} (the pack the "
                "rollback deploys)",
                only,
            )


def _rollback_preflight(snap: Snapshot, standing: Standing) -> None:
    """Prove elevation BEFORE the first mutation of a rollback that must
    rebuild the system leg — a refusal here leaves everything untouched.

    An automatic rollback does not come through here: its elevation was
    proven when the update started, and a lapse at that point is one more
    leg the report names (``ROLLBACK INCOMPLETE``).
    """
    if standing.system_rebuilds(snap):
        # An unreachable profile was already refused by _rollback_refusals.
        _elevation_preflight(_transport())


def _rollback_lines(snap: Snapshot, *, dry_run: bool, standing: Standing) -> list[str]:
    """The rollback plan: current → ``from`` per leg, then the steps."""
    transport = _transport()
    moved = snap.to_user_cli != snap.from_user_cli
    row = "  {leg:<19}{now:<17}{back_to}"
    lines = [
        f"vesma self-update — rollback plan{' (dry-run)' if dry_run else ''}",
        f"snapshot: {_display(_snapshot_path())} "
        f"(status {snap.status.value}, scope {snap.scope.value})",
        f"update on record: {snap.from_user_cli} → {snap.to_user_cli} — "
        "back to the state before it",
        "",
        row.format(leg="leg", now="now", back_to="back to"),
        row.format(
            leg="user CLI",
            now=_running_version(),
            back_to=snap.from_user_cli if moved else "unchanged",
        ),
    ]
    packs_to_move = tuple(name for name in snap.to_integration if standing.pack_moved(snap, name))
    for name in snap.to_integration:
        before = snap.from_integration.get(name)
        if name in packs_to_move:
            back = f"v{snap.from_user_cli}"
            if before not in (None, back):
                back += (
                    f" (pack of vesma {snap.from_user_cli}; "
                    f"the earlier stamp {before} is not reproducible)"
                )
        else:
            back = f"{before or 'not deployed'} (never moved)"
        lines.append(
            row.format(
                leg=f"integration {name}",
                now=(f"v{standing.packs_now[name]}" if name in packs_to_move else before)
                or "not deployed",
                back_to=back,
            )
        )
    lines.append(
        row.format(
            leg="hooks wrapper",
            now="current",
            back_to=(
                f"restore {len(snap.hooks_backup)} file(s) from the backup"
                if snap.hooks_backup
                else "nothing was backed up"
            ),
        )
    )
    rebuild = False
    if snap.from_system is not None:
        system_now = standing.system_now
        back = f"{snap.from_system} (never moved)"
        if system_now is not None and standing.system_moved:
            target = standing.system_target(snap)
            rebuild = standing.system_rebuilds(snap)
            back = f"{target} (already back)"
            if rebuild:
                back = f"{target} — re-materialized from PyPI (network needed)"
                if target != snap.from_system:
                    back += (
                        f"; not {snap.from_system}, its revision before the update — only a "
                        f"vesma {snap.from_user_cli} binary exists to rebuild it"
                    )
        lines.append(
            row.format(
                leg="system profile",
                now=(system_now.version or system_now.detail or _UNREACHABLE)
                if system_now is not None
                else snap.from_system,
                back_to=back,
            )
        )
        lines.append(
            row.format(
                leg="service vesma",
                now="active" if (_service_state(transport) or "") == "active" else "not active",
                back_to="restart (sudo)" if rebuild else "no restart needed",
            )
        )
    steps: list[tuple[str, str]] = []
    if moved:
        steps.append(("user CLI", f"{snap.to_user_cli} → {snap.from_user_cli}"))
        steps.append(("hand-over", f"continue in vesma {snap.from_user_cli}"))
    if packs_to_move:
        steps.append(("integration", "update: " + ", ".join(packs_to_move)))
    if snap.hooks_backup:
        steps.append(("hooks wrapper", f"restore {len(snap.hooks_backup)} file(s) from the backup"))
    if rebuild:
        steps.append(("system profile", transport.render_elevated(snap.binary, "system", "update")))
        steps.append(("service", _service_restart_render(transport)))
    gates = ["user-cli-version"]
    if packs_to_move:
        gates.append("integration")
    if snap.hooks_backup:
        gates.append("hooks-wrapper")
    if rebuild:
        gates += ["system-version", "service-active", f"REST /health {_REST_TIMES}"]
    steps.append(("gates", ", ".join(gates) + f" — expecting {snap.from_user_cli}"))
    lines += ["", "steps (in order)"]
    lines += [f"  {number}. {name:<21}{what}" for number, (name, what) in enumerate(steps, start=1)]
    lines.append("exit codes: 0 rolled back · 1 refused · 3 ROLLBACK INCOMPLETE")
    return lines


# ── entry points ─────────────────────────────────────────────────────────────


def _resume(snap: Snapshot, *, scope: uc.Scope, verbose: bool, handover: str | None) -> int:
    """An unfinished confirmed snapshot resumes — without asking again."""
    running = _running_version()
    if snap.status in (Status.PLANNED, Status.USER_CLI_APPLIED):
        if scope is uc.Scope.USER and snap.scope is uc.Scope.ALL:
            raise RefusalError(
                "the unfinished snapshot has scope all — a --scope user run cannot resume it "
                "(it never elevates)",
                "finish it on the host with `vesma self-update --yes`, or undo it with "
                "`vesma self-update rollback`",
            )
        if running == snap.to_user_cli:
            user_cli_done = True
        elif running == snap.from_user_cli and snap.status is Status.PLANNED:
            user_cli_done = False
        else:
            raise RefusalError(
                f"the unfinished snapshot (status {snap.status.value}) does not match the "
                f"running vesma {running} — it recorded {snap.from_user_cli} → {snap.to_user_cli}",
                "inspect the snapshot, then run `vesma self-update rollback` or move the file away",
            )
        if handover is None:
            # A hand-over child picks up what its supervisor wrote seconds ago —
            # that is the normal flow, not a resume worth a banner.
            _say(
                f"resuming the unfinished update (snapshot status: {snap.status.value}) — its "
                "plan was confirmed before; no new confirmation is asked"
            )
        with _locked(handover) as lock:
            ctx = _Run(lock, verbose, supervised=handover is not None)
            return (
                _apply_remaining(ctx, snap)
                if user_cli_done
                else _supervise(ctx, snap, preflight=True)
            )
    standing = _standing(snap)
    _rollback_refusals(snap, standing)
    if handover is None:
        _say(
            f"resuming the rollback of the unfinished update (snapshot status: {snap.status.value})"
        )
        # An operator-initiated rollback proves elevation before its first
        # mutation; the legs of a hand-over child report it instead.
        _rollback_preflight(snap, standing)
    with _locked(handover) as lock:
        ctx = _Run(lock, verbose, supervised=handover is not None)
        return _rollback_drive(ctx, snap, rolled_back_code=EXIT_ROLLED_BACK)


def _run(*, scope: uc.Scope, yes: bool, dry_run: bool, verbose: bool) -> int:
    handover = os.environ.pop(_LOCK_FD_ENV, None)
    existing = _load_snapshot()
    unfinished = _unfinished(existing)
    if unfinished is not None and not dry_run:
        return _resume(unfinished, scope=scope, verbose=verbose, handover=handover)
    dist, installed, shape = _user_cli()
    target = _resolve_target(dist)
    inv = _inventory(scope, target, dist, installed, shape)
    if inv.console_script is None:
        raise RefusalError(
            "the `vesma` console script of this environment was not found — the plan cannot "
            "name the binary the gates and the system leg run",
        )
    changelog = _changelog_lines(installed, target.version) if _user_cli_moves(inv) else []
    lines = _plan_lines(inv, dry_run=dry_run, changelog=changelog)
    if unfinished is not None:
        lines.append(
            f"note: an unfinished snapshot (status {unfinished.status.value}) is on record — "
            "a real run resumes it without asking"
        )
    if existing is not None and existing.status is Status.ROLLBACK_FAILED:
        lines.append(
            "note: the last update ended ROLLBACK INCOMPLETE — applying this plan replaces its "
            "record; `vesma self-update rollback` resumes that rollback instead"
        )
    if dry_run and os.geteuid() == 0 and _has_user_owned_leg(inv):
        lines.append(
            "note: a real run refuses as root while a user-owned leg is planned — run as the user"
        )
    _say("\n".join(lines))
    if dry_run:
        return EXIT_OK
    if _system_unreachable(inv):
        raise RefusalError(
            f"the system profile is {inv.system.detail or _UNREACHABLE} — scope all cannot update "
            "it from here",
            "re-run with --scope user to update only what your user owns (never elevates),",
            "or run `vesma self-update` on the HOST.",
        )
    if _plan_is_empty(inv):
        return EXIT_OK
    if os.geteuid() == 0 and _has_user_owned_leg(inv):
        raise RefusalError(
            "running as root while a user-owned leg is planned — root would leave root-owned "
            "files in the user's venv and harness directories",
            "run as the user; root belongs to the system leg only (`sudo vesma system update`)",
        )
    if not yes:
        if not uc._stdin_is_tty():
            _say("")
            _say(
                "nothing was changed — re-run with --yes to apply, or run in a terminal to "
                "confirm the plan"
            )
            return EXIT_OK
        if not typer.confirm("Apply the plan?", default=False):
            _say("aborted — nothing was changed")
            return EXIT_OK
    if _system_planned(inv):
        _elevation_preflight(inv.transport)
    with _locked(handover) as lock:
        current = _load_snapshot()
        if existing != current:
            # The plan waited for a confirmation; meanwhile another run
            # finished and changed what the plan was built from.
            raise RefusalError(
                "another `vesma self-update` run finished while this plan waited — the plan was "
                "built before it",
                "nothing was changed — re-run to plan against the current state",
            )
        snap = _record(_new_snapshot(inv))
        return _supervise(
            _Run(lock, verbose, supervised=handover is not None), snap, preflight=False
        )


def _rollback(*, yes: bool, dry_run: bool, verbose: bool) -> int:
    snap = _load_snapshot()
    if snap is None:
        raise RefusalError(
            "there is no self-update snapshot — nothing to roll back",
            "a snapshot is written right before the first change of a `vesma self-update` run",
        )
    if snap.status is Status.ROLLED_BACK:
        raise RefusalError(
            "the last update is already rolled back",
            "a new update starts with `vesma self-update`",
        )
    standing = _standing(snap)
    _rollback_refusals(snap, standing)
    _say("\n".join(_rollback_lines(snap, dry_run=dry_run, standing=standing)))
    if dry_run:
        return EXIT_OK
    if not yes:
        if not uc._stdin_is_tty():
            _say("")
            _say(
                "nothing was changed — re-run with --yes to roll back, or run in a terminal "
                "to confirm"
            )
            return EXIT_OK
        if not typer.confirm("Roll back to the state before the last update?", default=False):
            _say("aborted — nothing was changed")
            return EXIT_OK
    handover = os.environ.pop(_LOCK_FD_ENV, None)
    with _locked(handover) as lock:
        ctx = _Run(lock, verbose, supervised=handover is not None)
        # The plan may have waited for a confirmation: look again under the lock.
        standing = _standing(snap)
        _rollback_refusals(snap, standing)
        _rollback_preflight(snap, standing)
        return _rollback_drive(ctx, snap, rolled_back_code=EXIT_OK)


def run(*, scope: uc.Scope, yes: bool, dry_run: bool, verbose: bool) -> int:
    """``vesma self-update`` — the one-command flow. Returns the exit code."""
    try:
        return _run(scope=scope, yes=yes, dry_run=dry_run, verbose=verbose)
    except RefusalError as exc:
        _say(f"REFUSED — {exc}")
        for hint in exc.hints:
            _say(f"  {hint}")
        return EXIT_REFUSED
    except (OSError, StepFailureError) as exc:
        logger.exception("self-update aborted")
        _say(f"ABORTED — {_clean(str(exc))}")
        _say(
            "the snapshot keeps the state: re-run `vesma self-update` (it resumes), or undo with "
            "`vesma self-update rollback`"
        )
        return EXIT_REFUSED


def rollback(*, yes: bool, dry_run: bool, verbose: bool) -> int:
    """``vesma self-update rollback`` — back to the state before the last update."""
    try:
        return _rollback(yes=yes, dry_run=dry_run, verbose=verbose)
    except RefusalError as exc:
        _say(f"REFUSED — {exc}")
        for hint in exc.hints:
            _say(f"  {hint}")
        return EXIT_REFUSED
    except (OSError, StepFailureError) as exc:
        logger.exception("self-update rollback aborted")
        _say(f"ABORTED — {_clean(str(exc))}")
        _say("re-run `vesma self-update rollback` — it resumes from the snapshot")
        return EXIT_ROLLBACK_INCOMPLETE
