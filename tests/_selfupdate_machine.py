"""The fake machine the one-command self-update tests run against (card 59644749).

Spec section 10 forbids the tests to touch the network, real pip, real sudo,
real systemctl or the real home. :class:`Machine` is the answer: it stands
behind every external-effect seam of ``vesma.cli.self_update_orchestrator``
(``_capture`` for every subprocess, ``_http_status``, ``_spawn_child``,
``_fetch_latest``, ``_fetch_changelog``) and behind the apply path's
``update_cmd.pin_user_cli``, answering from a handful of mutable fields.

The hand-over is simulated FAITHFULLY, not stubbed away: the fake
``_spawn_child`` re-enters the real engine (``orch.run``) in-process with
the child's version set to what the fake pip just put on disk and the
lock-fd variable set exactly as the real hand-over sets it — so the child
code path (resume, steps, gates, the rollback hand-over back to the old
binary) is the production code, driven end to end in one process.

Every test file that uses the machine also installs
:func:`forbid_real_effects` as an autouse net: a real ``subprocess.run`` and
a real ``urlopen`` raise.
"""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import typer

import vesma.cli.self_update_orchestrator as orch
import vesma.cli.update_cmd as uc
from vesma.cli.integration import DeployResult, DeployStatus, FileResult, VerifyResult

#: The fake machine's FHS paths — never the real ``/usr/local/lib/vesma``.
SYS_ROOT = Path("/vesma-test/usr/local/lib/vesma")
ENGINE_LINK = SYS_ROOT / "venv"
VENVS_ROOT = SYS_ROOT / "venvs"
SYSTEM_BINARY = ENGINE_LINK / "bin" / "vesma"
UNIT = "vesma.service"

_XDG_VARS = (
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
)


def _forbidden(what: str) -> Any:  # pragma: no cover — guard
    raise AssertionError(f"a real {what} happened in the self-update tests")


def forbid_real_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing real ever runs: no subprocess, no network request."""
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _forbidden("subprocess"), raising=True)
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda *a, **kw: _forbidden("network request"), raising=True
    )


class _Target:
    def __init__(self, name: str) -> None:
        self.name = name

    def is_detected(self) -> bool:
        return True  # ``_Targets`` only hands out detected harnesses


class _Targets:
    """``load_targets()`` over the machine's harness table."""

    def __init__(self, machine: Machine) -> None:
        self._machine = machine

    def detected(self) -> tuple[_Target, ...]:
        return tuple(_Target(name) for name in self._machine.integration)

    def get(self, name: str) -> _Target | None:
        return _Target(name) if name in self._machine.integration else None


class _FakeIntegrationManager:
    """Stands in for ``IntegrationManager``: stamps and counts from the machine.

    ``verify`` answers against the version it was constructed for, exactly
    like the real one (a deployed stamp that differs is stale, nothing
    deployed is missing); ``update`` stamps the target with that version.
    """

    def __init__(self, machine: Machine, version: str) -> None:
        self._machine = machine
        self.version = version

    def verify(self, target_name: str) -> VerifyResult:
        state = self._machine.integration.get(target_name)
        if state is None or state["deployed"] is None:
            status, deployed = DeployStatus.MISSING, None
        elif state["deployed"] != self.version:
            status, deployed = DeployStatus.STALE, state["deployed"]
        else:
            status, deployed = DeployStatus.CURRENT, state["deployed"]
        return VerifyResult(
            target_name=target_name,
            files=[FileResult(Path("<pack>"), Path("<deployed>"), status, deployed)],
        )

    def update(self, target_name: str) -> DeployResult:
        machine = self._machine
        machine.log.append(f"integration {target_name}")
        if machine.integration_error is not None:
            error = machine.integration_error
            if machine.integration_error_once:  # a transient failure: the rollback succeeds
                machine.integration_error = None
            raise error
        machine.integration[target_name]["deployed"] = self.version
        return DeployResult(target_name=target_name)


@dataclasses.dataclass
class Machine:
    """One fake installation. Defaults: 6.18.0 everywhere, 6.19.0 on PyPI."""

    home: Path
    #: every chunk the engine printed, in order
    out: list[str] = dataclasses.field(default_factory=list)
    #: the step timeline — pins, spawns, system update, restart…
    log: list[str] = dataclasses.field(default_factory=list)
    #: every argv the engine passed to ``_capture``
    calls: list[list[str]] = dataclasses.field(default_factory=list)
    #: every argv that carried ``sudo``
    sudo: list[list[str]] = dataclasses.field(default_factory=list)
    pins: list[str] = dataclasses.field(default_factory=list)
    #: ``verbose`` of every pin, in order
    pin_verbose: list[bool] = dataclasses.field(default_factory=list)
    spawns: list[list[str]] = dataclasses.field(default_factory=list)
    spawn_lock_fds: list[int] = dataclasses.field(default_factory=list)
    inherit_calls: list[list[str]] = dataclasses.field(default_factory=list)
    prompts: list[str] = dataclasses.field(default_factory=list)

    #: ``(dist, installed)``; ``dist_missing`` makes it a source checkout
    dist: tuple[str, str] = ("vesma", "6.18.0")
    dist_missing: bool = False
    latest: str | None = "6.19.0"
    latest_error: Exception | None = None
    cached: str | None = None
    changelog: str | None = None
    changelog_error: Exception | None = None
    pip_rc: int = 0

    #: the code the test process has "in memory" vs the package on disk
    memory_version: str = "6.18.0"
    disk_version: str = "6.18.0"
    #: set while the fake hand-over child runs — its ``__version__``
    child_version: str | None = None
    #: disk versions whose ``vesma --version`` is broken
    broken_versions: set[str] = dataclasses.field(default_factory=set)
    #: raise from the fake spawn — a supervisor that died with its child
    child_crash: BaseException | None = None

    system_version: str | None = None
    components: tuple[str, ...] = ()
    service: str = "active"
    service_after_restart: str | None = None
    rest: int | None = None
    rest_script: list[int | None] | None = None
    #: system revisions whose service does not answer REST (a broken release)
    rest_dead_versions: set[str] = dataclasses.field(default_factory=set)
    sudo_rc: int = 0
    password_ok: bool = False
    system_update_rc: int = 0
    #: exit codes per ``system update`` call (the last one repeats)
    system_update_script: list[int] | None = None
    system_update_stderr: str = ""
    restart_rc: int = 0
    restarts: int = 0
    in_container: bool = False
    host_exec: bool = True
    tty: bool = False
    #: what the confirmation prompt answers
    confirm_answer: bool = False
    euid: int = 1000

    #: harness name → its state (``deployed`` = the deployed stamp or None)
    integration: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    integration_error: Exception | None = None
    #: ``integration_error`` is raised once, then cleared
    integration_error_once: bool = False

    #: the snapshot as it existed when the FIRST pin ran (pin 1: written first)
    snapshot_at_first_pin: dict[str, Any] | None = None
    #: the engine output that preceded the FIRST pin (pin 4: plan first)
    out_at_first_pin: list[str] | None = None

    # ── paths of this installation ───────────────────────────────────────────

    @property
    def venv_root(self) -> Path:
        return self.home / ".local" / "share" / "vesma" / "venv"

    @property
    def console_script(self) -> Path:
        return self.venv_root / "bin" / "vesma"

    @property
    def hooks_dir(self) -> Path:
        return self.home / ".local" / "share" / "vesma" / "zcode-hooks"

    @property
    def catalog_dir(self) -> Path:
        return self.home / ".local" / "share" / "vesma" / "self-update"

    @property
    def snapshot_path(self) -> Path:
        return self.catalog_dir / "snapshot.json"

    @property
    def text(self) -> str:
        return "\n".join(self.out)

    # ── the seams ────────────────────────────────────────────────────────────

    def transport(self) -> orch.Transport:
        if not self.in_container:
            return orch.Transport((), "local")
        if not self.host_exec:
            return orch.Transport(
                (),
                "unreachable",
                reachable=False,
                detail="inside a container without distrobox-host-exec",
            )
        return orch.Transport(("distrobox-host-exec",), "distrobox-host-exec (inside container)")

    def say(self, text: str) -> None:
        self.out.append(text)
        typer.echo(text)

    def next_rest(self, *args: object, **kwargs: object) -> int | None:
        """The next REST answer: a script (its last value repeats), a broken
        release, or a constant."""
        if self.rest_script is not None:
            return self.rest_script.pop(0) if len(self.rest_script) > 1 else self.rest_script[0]
        if self.system_version in self.rest_dead_versions:
            return None
        return self.rest

    def capture(self, argv: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        """Answer one captured subprocess from the machine's state."""
        self.calls.append(list(argv))
        tail = list(argv)
        if tail[:1] == ["distrobox-host-exec"]:
            tail = tail[1:]
        script = str(self.console_script)

        def done(rc: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(list(argv), rc, stdout=out, stderr=err)

        if tail[:1] == ["sudo"]:
            self.sudo.append(list(argv))  # the FULL argv, transport prefix included
            if tail[1:] == ["-n", "true"]:
                return done(
                    self.sudo_rc, "", "sudo: a password is required\n" if self.sudo_rc else ""
                )
            if tail[1:3] == ["-n", script] and tail[3:] == ["system", "update"]:
                self.log.append("system update")
                rc = self.system_update_rc
                if self.system_update_script is not None:
                    rc = (
                        self.system_update_script.pop(0)
                        if len(self.system_update_script) > 1
                        else self.system_update_script[0]
                    )
                if rc == 0:
                    # `system update` materializes the RUNNING binary's version
                    self.system_version = self.disk_version
                    return done(0, f"system profile at {self.disk_version}\n")
                return done(rc, "", self.system_update_stderr)
            if tail[1:] == ["-n", "systemctl", "restart", UNIT]:
                self.log.append("restart")
                self.restarts += 1
                if self.restart_rc == 0:
                    self.service = self.service_after_restart or self.service
                return done(self.restart_rc)
            raise AssertionError(f"unexpected elevated argv in the self-update tests: {argv}")
        if tail == ["readlink", str(ENGINE_LINK)]:
            return done(0, f"venv-{self.system_version}\n") if self.system_version else done(1)
        if tail == ["ls", "-1", str(VENVS_ROOT)]:
            names = [*self.components, *(f"{c}-{self.system_version}" for c in self.components)]
            return done(0, "\n".join(sorted(names)) + "\n")
        if tail == ["systemctl", "is-active", UNIT]:
            return done(0 if self.service == "active" else 3, self.service + "\n")
        if tail == [script, "--version"]:
            self.log.append(f"--version (disk {self.disk_version})")
            if self.disk_version in self.broken_versions:
                return done(1, "", "Traceback: ImportError: No module named 'vesma.cli'\n")
            return done(0, f"vesma {self.disk_version}\n")
        if tail == [str(SYSTEM_BINARY), "--version"]:
            return done(0, f"vesma {self.system_version}\n")
        raise AssertionError(f"unexpected subprocess in the self-update tests: {argv}")

    def pin(self, console: object, target: str, *, verbose: bool = False) -> uc.UserCliPin:
        """``update_cmd.pin_user_cli``: the pip pin moves the disk version."""
        self.pins.append(target)
        self.pin_verbose.append(verbose)
        self.log.append(f"pin {target}")
        if self.out_at_first_pin is None:
            self.out_at_first_pin = list(self.out)
        if self.snapshot_at_first_pin is None and self.snapshot_path.exists():
            self.snapshot_at_first_pin = json.loads(self.snapshot_path.read_text())
        if self.pip_rc:
            return uc.UserCliPin(self.dist[0], self.dist[1], target, self.pip_rc)
        self.disk_version = target
        return uc.UserCliPin(self.dist[0], self.dist[1], target, 0)

    def spawn(self, argv: list[str], *, lock_fd: int) -> int:
        """The hand-over: re-enter the real engine as the child would run it."""
        self.spawns.append(list(argv))
        self.spawn_lock_fds.append(lock_fd)
        self.log.append("spawn")
        if self.child_crash is not None:
            raise self.child_crash
        assert lock_is_held(self.catalog_dir / "lock"), "the lock must be held across the hand-over"
        previous = self.child_version
        self.child_version = self.disk_version  # what the fake pip just installed
        os.environ[orch._LOCK_FD_ENV] = str(lock_fd)  # as the real hand-over passes it
        try:
            scope = uc.Scope.USER if argv[-2:] == ["--scope", "user"] else uc.Scope.ALL
            verbose = "--verbose" in argv  # the hand-over carries the operator's choice
            return orch.run(scope=scope, yes=True, dry_run=False, verbose=verbose)
        finally:
            self.child_version = previous
            os.environ.pop(orch._LOCK_FD_ENV, None)

    def answer_confirm(self, prompt: str, **kwargs: object) -> bool:
        self.prompts.append(str(prompt))
        return self.confirm_answer

    def run_inherit(self, argv: list[str]) -> int | None:
        """``sudo true`` with the inherited terminal: the password retry.

        A successful prompt caches the credential, as real sudo does — the
        ``sudo -n`` calls that follow succeed.
        """
        self.inherit_calls.append(list(argv))
        self.log.append("sudo with password")
        if self.password_ok:
            self.sudo_rc = 0
            return 0
        return 1

    def _fetch_latest(self, dist: str) -> str:
        if self.latest_error is not None:
            raise self.latest_error
        assert self.latest is not None, "the machine has no PyPI answer"
        return self.latest

    def _fetch_changelog(self, url: str) -> str:
        self.log.append(f"changelog {url}")
        if self.changelog_error is not None:
            raise self.changelog_error
        assert self.changelog is not None, "the machine has no changelog"
        return self.changelog

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Machine:
        """Wire the machine behind every seam. Returns ``self`` for inline use."""
        self.home.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HOME", str(self.home))
        for var in _XDG_VARS:
            monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv(orch._LOCK_FD_ENV, raising=False)
        self.console_script.parent.mkdir(parents=True, exist_ok=True)
        self.console_script.write_text("#!/bin/sh\n", encoding="utf-8")

        venv_root = self.venv_root
        shape = uc.InstallShape(uc.OWNED_VENV, venv_root, venv_root / uc._OWNED_VENV_MARKER)
        set = monkeypatch.setattr
        set(orch, "_say", self.say)
        set(orch, "_running_version", lambda: self.child_version or self.memory_version)
        # the dist is read from disk, as importlib.metadata does: it follows
        # whatever the fake pip last installed
        set(
            orch,
            "_detect_dist",
            lambda: None if self.dist_missing else (self.dist[0], self.disk_version),
        )
        set(orch, "_fetch_latest", self._fetch_latest)
        set(orch, "_cached_latest", lambda dist: self.cached)
        set(orch, "_fetch_changelog", self._fetch_changelog)
        set(orch, "_http_status", self.next_rest)
        set(orch, "_sleep", lambda seconds: None)
        set(orch, "_capture", self.capture)
        set(orch, "_run_inherit", self.run_inherit)
        set(orch, "_spawn_child", self.spawn)
        set(orch, "_system_paths", lambda: (ENGINE_LINK, VENVS_ROOT, SYSTEM_BINARY, UNIT))
        set(orch, "_transport", self.transport)
        set(orch, "load_targets", lambda: _Targets(self))
        set(orch, "IntegrationManager", lambda version: _FakeIntegrationManager(self, version))
        set(uc, "_install_shape", lambda: shape)
        set(uc, "pin_user_cli", self.pin)
        set(uc, "_stdin_is_tty", lambda: self.tty)
        set(
            uc,
            "_distrobox_context",
            lambda: (self.in_container, "ubuntu" if self.in_container else None, None),
        )
        set(typer, "confirm", self.answer_confirm)
        set(os, "geteuid", lambda: self.euid)
        replace = orch._hooks_replace

        def logged_replace(names: tuple[str, ...]) -> None:
            self.log.append("hooks refresh")
            replace(names)

        set(orch, "_hooks_replace", logged_replace)
        return self

    # ── conveniences for the tests ───────────────────────────────────────────

    def run(self, *, scope: uc.Scope = uc.Scope.ALL, yes: bool = True) -> int:
        return orch.run(scope=scope, yes=yes, dry_run=False, verbose=False)

    def dry_run(self, *, scope: uc.Scope = uc.Scope.ALL) -> int:
        return orch.run(scope=scope, yes=True, dry_run=True, verbose=False)

    def snapshot(self) -> dict[str, Any]:
        return json.loads(self.snapshot_path.read_text())

    def timeline(self) -> list[str]:
        """The step log without the ``--version`` probes."""
        return [entry for entry in self.log if not entry.startswith("--version")]


# ── free helpers ─────────────────────────────────────────────────────────────


def lock_is_held(path: Path) -> bool:
    """True when another open file description holds the flock on ``path``."""
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def tree(root: Path) -> dict[str, bytes | None]:
    """Every path under ``root`` → its bytes (``None`` for a directory)."""
    if not root.exists():
        return {}
    return {
        str(path.relative_to(root)): None if path.is_dir() else path.read_bytes()
        for path in sorted(root.rglob("*"))
    }


def with_system(m: Machine, *, version: str = "6.18.0") -> Machine:
    """Give the machine a system profile (6.18.0, two components, healthy)."""
    m.system_version = version
    m.components = ("mcp-front", "metrics")
    m.rest = 200
    return m


def deploy_hooks(m: Machine, *, differing: int = 1) -> list[str]:
    """Install the packaged wrapper scripts into the home, ``differing`` of them altered."""
    packaged = orch._packaged_hooks_dir()
    assert packaged is not None, "the packaged copy of the hook scripts must resolve"
    m.hooks_dir.mkdir(parents=True, exist_ok=True)
    names = sorted(path.name for path in packaged.glob("*.py"))
    for index, name in enumerate(names):
        data = (packaged / name).read_bytes()
        if index < differing:
            data += b"\n# locally patched\n"
        dest = m.hooks_dir / name
        dest.write_bytes(data)
        dest.chmod(0o755)  # the runbook's `install -m 755`
    return names


def use_real_integration(m: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    """Switch the integration leg to the REAL ``load_targets``/``IntegrationManager``."""
    from vesma.cli.integration import IntegrationManager, load_targets

    monkeypatch.setattr(orch, "load_targets", load_targets)
    monkeypatch.setattr(orch, "IntegrationManager", IntegrationManager)
    update = orch._integration_update

    def logged(name: str) -> tuple[int, int]:
        m.log.append(f"integration {name}")
        return update(name)

    monkeypatch.setattr(orch, "_integration_update", logged)
