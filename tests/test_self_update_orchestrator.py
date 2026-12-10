"""Engine pins of the one-command self-update orchestrator (card 59644749).

Spec section 10 of ``vesma-self-update-spec-slice-20261210.md`` names ten
pins; every ``test_pinN_*`` below proves one of them against the ENGINE
(``vesma.cli.self_update_orchestrator``). The command-surface pins (flags,
help, exit codes through the CLI, the legacy forms) live in
``tests/test_selfupdate_one_command.py``.

Nothing here touches the real machine: every test runs against the fake
machine of ``tests/_selfupdate_machine.py`` (tmp HOME, subprocesses answered
at the ``_capture`` seam, the hand-over simulated by re-entering the real
engine in-process), and a real ``subprocess.run`` / ``urlopen`` raises.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import tests._selfupdate_machine as fm
import vesma.cli.self_update_orchestrator as orch
import vesma.cli.update_cmd as uc

_REAL_TRANSPORT = orch._transport
_REAL_SPAWN = orch._spawn_child

_CHANGELOG = """# Changelog

## [Unreleased]

### Added

- pending work

## [6.19.0] — 2026-12-11

### Fixed

- a fix

## [6.18.1] — 2026-12-10

### Changed

- a change

## [6.18.0] — 2026-12-08

### Added

- not in range

## [6.17.0] — 2026-12-05

- older
"""


def row(component: str, current: str, target: str, action: str) -> str:
    """One inventory row — the plan's fixed columns (19 / 17 / 15)."""
    return f"  {component:<19}{current:<17}{target:<15}{action}"


class _SupervisorDied(BaseException):
    """The test process "dies" with its child — a power loss mid-hand-over."""


@pytest.fixture(autouse=True)
def _nothing_real(monkeypatch: pytest.MonkeyPatch) -> None:
    fm.forbid_real_effects(monkeypatch)


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> fm.Machine:
    """An installed fake machine: HOME is ``tmp_path/home``; nothing else exists."""
    return fm.Machine(home=tmp_path / "home").install(monkeypatch)


def _full(m: fm.Machine) -> fm.Machine:
    """A machine with every leg present and stale: 6.18.0 → 6.19.0 everywhere."""
    fm.with_system(m)
    fm.deploy_hooks(m, differing=1)
    m.integration = {"zcode": {"deployed": "6.7.0"}}
    m.changelog = "## [6.19.0] — 2026-12-11\n\n### Fixed\n\n- plan first\n"
    return m


def _doc(m: fm.Machine, **changes: Any) -> dict[str, Any]:
    """A valid schema-1 snapshot document, ``changes`` applied on top."""
    stamp = "2026-12-10T20:00:00+00:00"
    doc: dict[str, Any] = {
        "schema": 1,
        "status": "applied",
        "confirmed": True,
        "scope": "all",
        "created_at": stamp,
        "updated_at": stamp,
        "from": {
            "user_cli": "6.18.0",
            "system": None,
            "system_components": [],
            "integration": {},
            "hooks_wrapper": "absent",
        },
        "to": {"user_cli": "6.19.0", "system": None, "integration": {}},
        "binary": str(m.console_script),
        "steps": [{"name": "user_cli", "state": "done"}],
        "failure": None,
        "hooks_backup": [],
    }
    doc.update(changes)
    return doc


def _timeline(m: fm.Machine) -> list[str]:
    """The step log without the ``--version`` probes and the changelog fetch."""
    skip = ("--version", "changelog ", "sudo with password")
    return [entry for entry in m.log if not entry.startswith(skip)]


def _rollback(m: fm.Machine, *, yes: bool = True, dry_run: bool = False) -> int:
    return orch.rollback(yes=yes, dry_run=dry_run, verbose=False)


# ── pin 1: the full cycle ────────────────────────────────────────────────────


def test_pin1_full_cycle_on_the_host(machine: fm.Machine) -> None:
    """Step order, snapshot before the first mutation, the exact elevation
    argv, the restart right after ``system update``, ``status=applied``, exit 0."""
    m = _full(machine)
    script = str(m.console_script)

    assert m.run() == orch.EXIT_OK

    # --yes confirmed the plan: exactly one forward pin
    assert m.pins == ["6.19.0"]
    # the snapshot was on disk BEFORE the first mutation
    first = m.snapshot_at_first_pin
    assert first is not None and first["status"] == "planned"
    assert first["to"]["user_cli"] == "6.19.0" and first["confirmed"] is True
    # step order: pin → hand-over → integration → hooks → system → restart
    assert _timeline(m) == [
        "pin 6.19.0",
        "spawn",
        "integration zcode",
        "hooks refresh",
        "system update",
        "restart",
    ]
    # the exact elevation argv — elevation is the SUFFIX of the (local) transport
    assert m.sudo == [
        ["sudo", "-n", "true"],  # the pre-flight, before the first mutation
        ["sudo", "-n", script, "system", "update"],
        ["sudo", "-n", "systemctl", "restart", fm.UNIT],
    ]
    # the restart follows the system update with nothing in between
    update_at = m.calls.index(["sudo", "-n", script, "system", "update"])
    assert m.calls[update_at + 1] == ["sudo", "-n", "systemctl", "restart", fm.UNIT]
    # the hand-over child is the new binary
    assert m.spawns == [[script, "self-update", "--yes"]]
    assert len(m.spawn_lock_fds) == 1
    # the final state
    snap = m.snapshot()
    assert snap["status"] == "applied"
    assert snap["to"] == {
        "user_cli": "6.19.0",
        "system": "6.19.0",
        "integration": {"zcode": "v6.19.0"},
    }
    assert snap["from"]["integration"] == {"zcode": "v6.7.0"}
    assert m.system_version == "6.19.0" and m.disk_version == "6.19.0"
    assert m.restarts == 1
    assert "done — every required gate is green (6.18.0 → 6.19.0)" in m.text


def test_pin1_full_cycle_inside_a_container_goes_through_distrobox_host_exec(
    machine: fm.Machine,
) -> None:
    """The box leg: every system call is ``distrobox-host-exec <argv>`` and the
    elevation stays the suffix — ``distrobox-host-exec sudo -n <abs> vesma
    system update``."""
    m = _full(machine)
    m.in_container = True  # the profile is NOT visible in the box
    script = str(m.console_script)
    host = "distrobox-host-exec"

    assert m.run() == orch.EXIT_OK

    assert m.sudo == [
        [host, "sudo", "-n", "true"],
        [host, "sudo", "-n", script, "system", "update"],
        [host, "sudo", "-n", "systemctl", "restart", fm.UNIT],
    ]
    # the reads ride the same transport…
    assert [host, "readlink", str(fm.ENGINE_LINK)] in m.calls
    assert [host, "ls", "-1", str(fm.VENVS_ROOT)] in m.calls
    assert [host, "systemctl", "is-active", fm.UNIT] in m.calls
    assert [host, str(fm.SYSTEM_BINARY), "--version"] in m.calls
    # …while the user's own binary runs locally
    assert [script, "--version"] in m.calls
    assert m.snapshot()["status"] == "applied"
    assert "  transport: distrobox-host-exec (inside container)" in m.text
    assert f"  {host} sudo -n {script} system update" in m.text


def test_hand_over_passes_the_lock_to_the_child_by_fd(
    machine: fm.Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real ``_spawn_child``: ``pass_fds`` carries the lock and the fd
    number travels in the environment for the child to adopt."""
    m = machine
    seen: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(argv=argv, kwargs=kwargs)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    m.catalog_dir.mkdir(parents=True)
    lock_fd = os.open(m.catalog_dir / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code = _REAL_SPAWN(["/x/vesma", "self-update", "--yes"], lock_fd=lock_fd)
    finally:
        os.close(lock_fd)

    assert code == 0
    assert seen["argv"] == ["/x/vesma", "self-update", "--yes"]
    assert seen["kwargs"] == {
        "check": False,
        "pass_fds": (lock_fd,),
        "env": {**os.environ, orch._LOCK_FD_ENV: str(lock_fd)},
    }


def test_hand_over_lock_adoption_checks_the_inode(tmp_path: Path) -> None:
    """Only a descriptor that IS our lock file is adopted — env is untrusted."""
    lock = tmp_path / "lock"
    lock.write_text("", encoding="utf-8")
    fd = os.open(lock, os.O_RDWR)
    other = os.open(tmp_path / "other", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        assert orch._adopt_handover_lock(lock, str(fd)) == fd
        assert orch._adopt_handover_lock(lock, str(other)) is None  # another file
        assert orch._adopt_handover_lock(lock, "999999") is None  # not even open
        assert orch._adopt_handover_lock(lock, "zero") is None  # not a number
        assert orch._adopt_handover_lock(lock, None) is None
    finally:
        os.close(fd)
        os.close(other)


# ── pin 2: the automatic rollback ────────────────────────────────────────────


def test_pin2_auto_rollback_when_the_rest_gate_degrades(machine: fm.Machine) -> None:
    """REST green before, red after the restart → pin back → the system leg from
    the OLD binary → gates → exit 2, ``rolled_back``, the reason in the report."""
    m = _full(machine)
    script = str(m.console_script)
    m.rest_dead_versions = {"6.19.0"}  # the new release's service is up, its REST is not

    assert m.run() == orch.EXIT_ROLLED_BACK

    # the service did come back active after the restart — only REST died
    assert f"  {'service-active':<21}ok — active" in m.text  # the service itself came back
    assert (
        f"  {'REST /health':<21}FAILED — expected 200 {orch._REST_TIMES}, got no answer "
        "(0 of 3 in a row)" in m.text
    )

    # forward, then back — and no second spawn: the rollback runs in the
    # supervisor, whose code equals the disk again after the pin back
    assert m.pins == ["6.19.0", "6.18.0"]
    assert m.spawns == [[script, "self-update", "--yes"]]
    # the system leg came BACK from the old binary: the pin back precedes it
    timeline = _timeline(m)
    assert timeline[timeline.index("pin 6.18.0") :] == [
        "pin 6.18.0",
        "integration zcode",
        "system update",
        "restart",
    ]
    assert m.system_version == "6.18.0" and m.disk_version == "6.18.0"
    assert m.restarts == 2
    snap = m.snapshot()
    assert snap["status"] == "rolled_back"
    assert snap["failure"] is not None and "REST /health" in snap["failure"]
    # the report carries the reason
    assert "rolling back automatically" in m.text
    assert "rolled back — the installation is at 6.18.0 again" in m.text
    assert "  reason: a gate degraded after the update: REST /health" in m.text
    # the pack and the wrapper came back too
    assert m.integration == {"zcode": {"deployed": "6.18.0"}}


def test_pin2_rollback_incomplete_is_exit_3_with_the_leg_table_and_manual_commands(
    machine: fm.Machine,
) -> None:
    """The system leg cannot come back → ROLLBACK INCOMPLETE: exit 3, the
    "leg: where it stands" table and the exact manual commands."""
    m = _full(machine)
    script = str(m.console_script)
    m.rest_dead_versions = {"6.19.0"}
    m.system_update_script = [0, 1]  # forward OK, the way back refused
    m.system_update_stderr = "install-state drift — refusing"

    assert m.run() == orch.EXIT_ROLLBACK_INCOMPLETE

    snap = m.snapshot()
    assert snap["status"] == "rollback_failed"
    assert "ROLLBACK INCOMPLETE" in m.text
    assert f"  {'leg':<19}stands at" in m.text
    assert f"    sudo -n {script} system update" in m.text
    assert "    sudo -n systemctl restart vesma.service" in m.text
    assert "then re-run `vesma self-update rollback`" in m.text
    # the user CLI did come back; the system leg did not
    assert m.disk_version == "6.18.0" and m.system_version == "6.19.0"


def test_pin2_broken_new_binary_fails_the_start_gate_and_rolls_back_before_any_spawn(
    machine: fm.Machine,
) -> None:
    """The start gate: a new binary that does not report its version is rolled
    back BEFORE a child is spawned; nothing else is touched."""
    m = _full(machine)
    m.broken_versions = {"6.19.0"}

    assert m.run() == orch.EXIT_ROLLED_BACK

    assert m.spawns == []  # rolled back before the hand-over
    assert m.pins == ["6.19.0", "6.18.0"]
    assert "start gate failed" in m.text
    # nothing else moved: no elevation, no restart; the pack and the wrapper stay
    assert m.sudo == [["sudo", "-n", "true"]]  # the pre-flight only
    assert m.restarts == 0 and m.system_version == "6.18.0"
    assert m.integration == {"zcode": {"deployed": "6.7.0"}}
    assert "hooks refresh" not in m.log
    assert m.snapshot()["status"] == "rolled_back"


# ── pin 3: dry-run ───────────────────────────────────────────────────────────


def test_pin3_dry_run_is_byte_stable_and_touches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two dry-runs: equal output bytes, the fixture tree unchanged, no
    mutating seam called, no snapshot."""
    m = _full(fm.Machine(home=tmp_path / "home").install(monkeypatch))
    before = fm.tree(m.home)

    assert m.dry_run() == orch.EXIT_OK
    first, calls = list(m.out), list(m.calls)
    m.out.clear()
    assert m.dry_run() == orch.EXIT_OK
    second = list(m.out)

    assert first == second
    assert fm.tree(m.home) == before
    assert not m.snapshot_path.exists() and not m.catalog_dir.exists()
    # no mutating seam
    assert m.pins == [] and m.spawns == [] and m.sudo == []
    assert m.inherit_calls == [] and m.restarts == 0
    assert not {"hooks refresh", "system update", "restart"} & set(m.log)
    # reads only — and elevation is never probed (the line is constant)
    assert {call[0] for call in calls} <= {"readlink", "ls", "systemctl"}
    assert "  (not probed in dry-run)" in m.text
    assert m.text.startswith("vesma self-update — plan (dry-run)\n")
    # no time stamps, durations or PIDs in the plan
    assert "T20:" not in m.text and "pid" not in m.text.lower()


# ── pin 4: plan first ────────────────────────────────────────────────────────


def test_pin4_without_yes_in_a_non_tty_prints_the_plan_and_changes_nothing(
    machine: fm.Machine,
) -> None:
    m = _full(machine)

    assert m.run(yes=False) == orch.EXIT_OK

    assert "steps (in order)" in m.text
    assert "re-run with --yes to apply" in m.text
    assert m.prompts == []  # never a prompt without a TTY
    assert m.pins == [] and m.spawns == [] and m.sudo == []
    assert not m.snapshot_path.exists() and not m.catalog_dir.exists()


def test_pin4_tty_confirm_no_changes_nothing(machine: fm.Machine) -> None:
    m = _full(machine)
    m.tty, m.confirm_answer = True, False

    assert m.run(yes=False) == orch.EXIT_OK

    assert m.prompts == ["Apply the plan?"]
    assert "aborted — nothing was changed" in m.text
    assert "steps (in order)" in m.text
    assert m.pins == [] and m.spawns == [] and m.sudo == []
    assert not m.snapshot_path.exists()


def test_pin4_tty_confirm_yes_applies_and_the_plan_precedes_the_first_mutation(
    machine: fm.Machine,
) -> None:
    m = _full(machine)
    m.tty, m.confirm_answer = True, True

    assert m.run(yes=False) == orch.EXIT_OK

    assert m.prompts == ["Apply the plan?"]
    assert m.pins == ["6.19.0"]
    assert m.snapshot()["status"] == "applied"
    # everything printed before the FIRST pin IS the plan — whole
    before_first_pin = "\n".join(m.out_at_first_pin or [])
    assert before_first_pin.startswith("vesma self-update — plan\ntarget: 6.19.0 (PyPI latest)\n")
    assert "steps (in order)" in before_first_pin
    assert before_first_pin.rstrip().endswith(
        "rollback: vesma self-update rollback (automatic when any gate degrades)"
    )


# ── pin 5: scope user / elevation ────────────────────────────────────────────


def test_pin5_scope_user_never_produces_a_sudo_argv(machine: fm.Machine) -> None:
    """A stale system profile exists — ``--scope user`` still never elevates,
    never restarts, and hands over with ``--scope user`` so the child cannot."""
    m = _full(machine)
    script = str(m.console_script)

    assert m.run(scope=uc.Scope.USER) == orch.EXIT_OK

    assert m.sudo == []
    assert all("sudo" not in call for call in m.calls)
    assert m.system_version == "6.18.0" and m.restarts == 0
    assert m.spawns == [[script, "self-update", "--yes", "--scope", "user"]]
    snap = m.snapshot()
    assert snap["scope"] == "user" and snap["to"]["system"] is None
    assert snap["status"] == "applied"
    assert m.disk_version == "6.19.0"
    assert m.integration == {"zcode": {"deployed": "6.19.0"}}
    # the plan is honest about what it skips and shows no elevation block
    assert "skipped (--scope user)" in m.text
    assert "\nelevation\n" not in m.text


def test_pin5_elevation_unavailable_non_interactively_is_exit_1_before_mutations(
    machine: fm.Machine,
) -> None:
    m = _full(machine)
    m.sudo_rc = 1  # no passwordless sudo
    m.tty = False

    assert m.run() == orch.EXIT_REFUSED

    assert m.pins == [] and m.spawns == []
    assert not m.snapshot_path.exists() and not m.catalog_dir.exists()
    # only the probe ran — no system update, no restart, no password retry
    assert m.sudo == [["sudo", "-n", "true"]]
    assert m.inherit_calls == []
    assert "nothing was changed" in m.text
    assert "--scope user" in m.text and "on the HOST in a terminal" in m.text


def test_elevation_interactive_on_the_host_retries_once_with_the_password(
    machine: fm.Machine,
) -> None:
    m = _full(machine)
    m.sudo_rc, m.password_ok, m.tty = 1, True, True

    assert m.run() == orch.EXIT_OK

    assert m.sudo == [
        ["sudo", "-n", "true"],
        ["sudo", "-n", str(m.console_script), "system", "update"],
        ["sudo", "-n", "systemctl", "restart", fm.UNIT],
    ]
    # exactly one retry, with the inherited terminal
    assert m.inherit_calls == [["sudo", "true"]]
    assert m.snapshot()["status"] == "applied"


def test_elevation_inside_a_container_never_asks_for_a_password(
    machine: fm.Machine,
) -> None:
    """Inside a container only ``-n`` exists — even with a TTY."""
    m = _full(machine)
    m.in_container, m.sudo_rc, m.password_ok, m.tty = True, 1, True, True

    assert m.run() == orch.EXIT_REFUSED

    assert m.inherit_calls == []
    assert m.pins == []
    assert "passwordless sudo (sudo -n) is possible" in m.text


# ── pin 7: the snapshot ──────────────────────────────────────────────────────


def _seed_snapshot(m: fm.Machine, payload: str) -> None:
    m.catalog_dir.mkdir(parents=True, exist_ok=True)
    m.snapshot_path.write_text(payload, encoding="utf-8")


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        json.dumps({"schema": 2, "status": "applied"}),  # a foreign schema
        json.dumps({"schema": 1, "status": "teleported"}),  # an unknown status
        '{"schema": 1, "status": "applied", "confirmed": "yes"}',  # a wrong type
        '{"schema": 1, "status": "applied", "steps": "none"}',
    ],
)
def test_pin7_a_corrupted_snapshot_refuses_before_any_mutation(
    machine: fm.Machine, payload: str
) -> None:
    m = _full(machine)
    _seed_snapshot(m, payload)

    assert m.run() == orch.EXIT_REFUSED

    # not valid JSON, a foreign schema, an unknown status, a wrong type — one door
    assert "REFUSED — the self-update snapshot" in m.text
    assert "nothing was changed — the file only records the last update" in m.text
    assert m.pins == [] and m.spawns == [] and m.sudo == []
    assert m.snapshot_path.read_text(encoding="utf-8") == payload  # never rewritten


@pytest.mark.parametrize(
    "changes",
    [
        {"from": {"user_cli": "6.18.0; rm -rf /"}},  # a version that is not a token
        {"from": {"user_cli": "6.18.0\n"}},  # ``$`` would accept this — ``\Z`` does not
        {"hooks_backup": ["../../.bashrc"]},  # a name that escapes the backup dir
        {"hooks_backup": ["-rf"]},  # not even a plain name
        {"to": {"user_cli": "6.19.0", "integration": {"zcode": None}}},  # no target stamp
    ],
)
def test_pin7_a_snapshot_whose_strings_cannot_be_used_safely_refuses(
    machine: fm.Machine, changes: dict[str, Any]
) -> None:
    """The strings become paths and argv: a bad one fails the validation."""
    m = _full(machine)
    _seed_snapshot(m, json.dumps(_doc(m, **changes)))

    assert m.run() == orch.EXIT_REFUSED

    assert "is corrupted" in m.text
    assert m.pins == [] and m.sudo == []


def test_pin7_a_snapshot_of_another_installation_refuses(machine: fm.Machine) -> None:
    """``binary`` is what the system leg runs under sudo — a snapshot naming
    ANOTHER installation's binary must never drive it."""
    m = _full(machine)
    _seed_snapshot(m, json.dumps(_doc(m, binary="/tmp/somewhere-else/venv/bin/vesma")))

    assert m.run() == orch.EXIT_REFUSED

    assert "records another installation" in m.text
    assert m.pins == [] and m.sudo == []


def test_pin7_a_parallel_run_is_refused_by_the_lock(machine: fm.Machine) -> None:
    m = _full(machine)
    m.catalog_dir.mkdir(parents=True)
    fd = os.open(m.catalog_dir / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another run holds it
        assert m.run() == orch.EXIT_REFUSED
    finally:
        os.close(fd)

    assert "another `vesma self-update` run is in progress" in m.text
    # only the read-only elevation probe ran (it precedes the lock): no mutation
    assert m.sudo == [["sudo", "-n", "true"]]
    assert m.pins == [] and m.spawns == [] and m.restarts == 0
    assert not m.snapshot_path.exists()


def test_pin7_an_unfinished_update_resumes_without_asking_again(machine: fm.Machine) -> None:
    """The supervisor died after the hand-over (status ``user_cli_applied``):
    the next bare run — the NEW binary, no TTY, no ``--yes`` — resumes it."""
    m = _full(machine)
    m.child_crash = _SupervisorDied()  # the first run dies with its child
    with pytest.raises(_SupervisorDied):
        m.run()
    assert m.snapshot()["status"] == "user_cli_applied"
    assert m.pins == ["6.19.0"] and m.disk_version == "6.19.0"

    m.child_crash = None
    m.memory_version = "6.19.0"  # the re-run IS the new binary
    m.out.clear()

    assert m.run(yes=False) == orch.EXIT_OK

    assert "resuming the unfinished update (snapshot status: user_cli_applied)" in m.text
    assert m.prompts == []  # confirmed before: no second confirmation
    assert m.pins == ["6.19.0"]  # the user CLI is not pinned again
    assert len(m.spawns) == 1  # …and nothing is spawned again
    assert m.snapshot()["status"] == "applied"
    assert m.system_version == "6.19.0" and m.restarts == 1


def test_an_unfinished_planned_snapshot_resumes_from_the_user_cli_step(
    machine: fm.Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash between the snapshot (``planned``) and the pin: the re-run is
    the OLD binary, starts at the user-CLI step and probes elevation afresh."""
    m = _full(machine)
    crash = _SupervisorDied()

    def dying_pin(console: object, target: str, *, verbose: bool = False) -> uc.UserCliPin:
        raise crash

    monkeypatch.setattr(uc, "pin_user_cli", dying_pin)
    with pytest.raises(_SupervisorDied):
        m.run()
    assert m.snapshot()["status"] == "planned"

    monkeypatch.setattr(uc, "pin_user_cli", m.pin)
    m.out.clear()

    assert m.run(yes=False) == orch.EXIT_OK

    assert "resuming the unfinished update (snapshot status: planned)" in m.text
    assert m.prompts == [] and m.pins == ["6.19.0"]
    # the first run's probe (before its crash), then this run's own
    probe, update, restart = (
        ["sudo", "-n", "true"],
        [
            "sudo",
            "-n",
            str(m.console_script),
            "system",
            "update",
        ],
        ["sudo", "-n", "systemctl", "restart", fm.UNIT],
    )
    assert m.sudo == [probe, probe, update, restart]
    assert m.snapshot()["status"] == "applied"


def test_pin7_an_unfinished_rollback_resumes(machine: fm.Machine) -> None:
    """``rolling_back`` on disk: the next bare run continues the rollback."""
    m = _full(machine)
    assert m.run() == orch.EXIT_OK
    m.memory_version = "6.19.0"  # the operator now runs the new binary
    m.child_crash = _SupervisorDied()  # …and dies right after the pin back
    with pytest.raises(_SupervisorDied):
        _rollback(m)
    assert m.snapshot()["status"] == "rolling_back"
    assert m.disk_version == "6.18.0" and m.system_version == "6.19.0"

    m.child_crash = None
    m.memory_version = "6.18.0"  # the old binary is on disk again
    m.out.clear()

    assert m.run(yes=False) == orch.EXIT_ROLLED_BACK

    assert (
        "resuming the rollback of the unfinished update (snapshot status: rolling_back)" in m.text
    )
    assert m.prompts == []
    assert m.system_version == "6.18.0"
    assert m.snapshot()["status"] == "rolled_back"


def test_an_unfinished_snapshot_that_does_not_match_the_running_binary_refuses(
    machine: fm.Machine,
) -> None:
    m = _full(machine)
    m.child_crash = _SupervisorDied()
    with pytest.raises(_SupervisorDied):
        m.run()
    m.child_crash = None
    m.out.clear()
    # memory is 6.18.0; the snapshot says the user CLI moved to 6.19.0

    assert m.run() == orch.EXIT_REFUSED

    assert "does not match the running vesma 6.18.0" in m.text
    assert m.pins == ["6.19.0"] and len(m.spawns) == 1


def test_a_scope_user_run_cannot_resume_an_all_scope_snapshot(machine: fm.Machine) -> None:
    m = _full(machine)
    m.child_crash = _SupervisorDied()
    with pytest.raises(_SupervisorDied):
        m.run()
    m.child_crash = None
    m.memory_version = "6.19.0"  # the new binary, as the timer would run it
    m.out.clear()

    assert m.run(scope=uc.Scope.USER) == orch.EXIT_REFUSED

    assert "--scope user run cannot resume it" in m.text
    assert m.sudo == [["sudo", "-n", "true"]]  # only the first run's pre-flight


def test_a_failed_user_cli_leg_is_a_finished_record_the_next_run_replaces(
    machine: fm.Machine,
) -> None:
    """pip itself failed: nothing was applied — exit 1, and a re-run starts a
    fresh plan instead of "resuming"."""
    m = _full(machine)
    m.pip_rc = 1

    assert m.run() == orch.EXIT_REFUSED

    snap = m.snapshot()
    assert snap["status"] == "failed"
    assert snap["steps"] == [{"name": "user_cli", "state": "failed"}]
    assert m.spawns == [] and m.sudo == [["sudo", "-n", "true"]]  # the pre-flight only

    m.pip_rc = 0
    m.out.clear()

    assert m.run() == orch.EXIT_OK

    assert "resuming" not in m.text
    assert m.snapshot()["status"] == "applied"


def test_snapshot_shape_and_file_modes(machine: fm.Machine) -> None:
    m = _full(machine)

    assert m.run() == orch.EXIT_OK

    assert stat.S_IMODE(m.catalog_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(m.snapshot_path.stat().st_mode) == 0o600
    assert stat.S_IMODE((m.catalog_dir / "hooks-backup").stat().st_mode) == 0o700
    snap = m.snapshot()
    assert snap["schema"] == 1
    assert snap["scope"] == "all" and snap["confirmed"] is True
    assert snap["from"] == {
        "user_cli": "6.18.0",
        "system": "6.18.0",
        "system_components": ["mcp-front", "metrics"],
        "integration": {"zcode": "v6.7.0"},
        "hooks_wrapper": "differs",
    }
    assert snap["steps"] == [
        {"name": "user_cli", "state": "done"},
        {"name": "integration", "state": "done"},
        {"name": "hooks_wrapper", "state": "done"},
        {"name": "system", "state": "done"},
        {"name": "service", "state": "done"},
    ]
    assert snap["binary"] == str(m.console_script)
    assert snap["failure"] is None
    assert snap["created_at"] and snap["updated_at"]


# ── pin 8: the CHANGELOG excerpt ─────────────────────────────────────────────


def test_pin8_changelog_sections_are_from_exclusive_to_inclusive_oldest_first() -> None:
    """``(6.18.0, 6.19.0]``: 6.18.1 and 6.19.0 make it, 6.18.0 and Unreleased
    do not; oldest at the top; the section text is rendered as it is written."""
    lines = orch.changelog_excerpt(_CHANGELOG, from_version="6.18.0", to_version="6.19.0")

    assert lines == [
        "## [6.18.1] — 2026-12-10",
        "",
        "### Changed",
        "",
        "- a change",
        "",
        "## [6.19.0] — 2026-12-11",
        "",
        "### Fixed",
        "",
        "- a fix",
    ]


def test_pin8_changelog_excerpt_is_capped_at_80_lines_with_one_pointer_line() -> None:
    # newest first: 20 sections of 11 lines each
    text = "".join(
        f"## [1.0.{n}]\n" + "".join(f"- line {n}.{k}\n" for k in range(10))
        for n in reversed(range(1, 21))
    )

    lines = orch.changelog_excerpt(text, from_version="1.0.0", to_version="1.0.20")

    assert len(lines) <= orch._CHANGELOG_MAX_LINES
    assert lines[-1] == "… more in the full changelog"
    assert lines.count("… more in the full changelog") == 1
    assert "## [1.0.20]" in lines and "## [1.0.1]" not in lines  # the newest win


def test_pin8_changelog_text_is_sanitized_before_it_is_printed() -> None:
    dirty = (
        "## [6.19.0] — 2026-12-11\n"
        "### Fixed\x1b[31m ANSI\x1b[0m\x07\r"
        "- bidi \u202eoverride\u202c nul\x00 bell\x07\n"
        "- keep\ttab\n"
    )

    joined = "\n".join(orch.changelog_excerpt(dirty, from_version="6.18.0", to_version="6.19.0"))

    for control in ("\x1b", "\x07", "\x00", "\r", "\u202e", "\u202c"):
        assert control not in joined
    # the words survive; the escape sequences lost their ESC — "[31m" is inert text
    assert "### Fixed[31m ANSI[0m- bidi override nul bell" in joined
    assert "keep\ttab" in joined


@pytest.mark.parametrize(
    "version", ["6.19.0/../../etc", "6.19.0\n", "6.19.0?x=1", "6.19.0 rc1", ""]
)
def test_pin8_an_injected_version_is_rejected_before_any_request(
    version: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested: list[str] = []
    monkeypatch.setattr(orch, "_fetch_changelog", lambda url: requested.append(url) or "")

    lines = orch._changelog_lines("6.18.0", version)

    assert requested == []
    assert lines == [f"changelog excerpt unavailable (version {version!r} is not a safe tag token)"]


def test_pin8_an_injected_pypi_version_is_refused_before_any_request_or_subprocess(
    machine: fm.Machine,
) -> None:
    m = _full(machine)
    m.latest = "6.19.0/../../etc"

    assert m.run() == orch.EXIT_REFUSED

    assert "refuses to use" in m.text
    assert m.calls == []  # not even the inventory reads ran
    assert not any(entry.startswith("changelog") for entry in m.log)
    assert m.pins == []


def test_pin8_an_unavailable_changelog_prints_the_fallback_line_and_the_plan_still_prints(
    machine: fm.Machine,
) -> None:
    m = _full(machine)
    m.changelog_error = OSError("no route to host")

    assert m.dry_run() == orch.EXIT_OK

    assert "changes 6.18.0 → 6.19.0 (CHANGELOG @ v6.19.0)" in m.text
    assert "  changelog excerpt unavailable (no route to host)" in m.text
    assert "steps (in order)" in m.text


def test_the_changelog_is_requested_for_the_validated_tag_only(machine: fm.Machine) -> None:
    m = _full(machine)

    assert m.dry_run() == orch.EXIT_OK

    assert (
        m.log.count(
            "changelog https://raw.githubusercontent.com/vesmaro/vesma/v6.19.0/CHANGELOG.md"
        )
        == 1
    )


# ── pin 9: the hooks wrapper ─────────────────────────────────────────────────


def test_pin9_a_wrapper_that_differs_is_stale_and_refreshed_atomically_with_a_backup(
    machine: fm.Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = fm.deploy_hooks(machine, differing=1)
    m = machine
    before = (m.hooks_dir / names[0]).read_bytes()

    leg = orch._hooks_leg()

    assert leg.state == "stale"
    assert leg.stale == (names[0],) and leg.differing == (names[0],) and leg.missing == ()
    replaced: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def recording_replace(src: str | Path, dst: str | Path) -> None:
        replaced.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", recording_replace)

    assert m.run(scope=uc.Scope.USER) == orch.EXIT_OK

    packaged = orch._packaged_hooks_dir()
    assert packaged is not None
    refreshed = m.hooks_dir / names[0]
    assert refreshed.read_bytes() == (packaged / names[0]).read_bytes() != before
    # atomic: a same-directory tmp file + os.replace, nothing left over. (The
    # snapshot's own writes go through os.replace too — filtered out here.)
    swapped = [src for src, dst in replaced if dst == refreshed]
    assert [str(src) for src in swapped] == [str(m.hooks_dir / f".{names[0]}.vesma-tmp")]
    assert not list(m.hooks_dir.glob(".*vesma-tmp"))
    assert stat.S_IMODE(refreshed.stat().st_mode) == 0o755  # the runbook's mode
    # the backup holds the pre-update bytes (written the same way) and is recorded
    backup = m.catalog_dir / "hooks-backup" / names[0]
    assert backup.read_bytes() == before
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert [str(src) for src, dst in replaced if dst == backup] == [
        str(backup.parent / f".{names[0]}.vesma-tmp")
    ]
    assert m.snapshot()["hooks_backup"] == [names[0]]
    # the sibling that already matched is exactly that — untouched
    assert (m.hooks_dir / names[1]).read_bytes() == (packaged / names[1]).read_bytes()


def test_hooks_swap_keeps_the_old_inode_for_a_running_hook(tmp_path: Path) -> None:
    """A hook that is executing right now keeps reading its OLD bytes."""
    dest = tmp_path / "hook.py"
    dest.write_bytes(b"print('old')\n")
    holder = dest.open("rb")
    source = tmp_path / "packaged.py"
    source.write_bytes(b"print('new')\n")

    try:
        orch._atomic_copy(source, dest, 0o755)
        assert holder.read() == b"print('old')\n"
    finally:
        holder.close()
    assert dest.read_bytes() == b"print('new')\n"


def test_hooks_swap_that_fails_midway_leaves_the_file_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "hook.py"
    dest.write_bytes(b"print('old')\n")
    source = tmp_path / "packaged.py"
    source.write_bytes(b"print('new')\n")

    def exploding(src: Path, dst: Path) -> None:
        dst.write_bytes(b"half-writ")
        raise OSError("disk full")

    monkeypatch.setattr(orch.shutil, "copyfile", exploding)

    with pytest.raises(OSError, match="disk full"):
        orch._atomic_copy(source, dest, 0o755)

    assert dest.read_bytes() == b"print('old')\n"
    assert not list(tmp_path.glob(".*vesma-tmp"))


def test_a_wrapper_file_missing_on_disk_is_refreshed_but_never_backed_up(
    machine: fm.Machine,
) -> None:
    names = fm.deploy_hooks(machine, differing=0)
    (machine.hooks_dir / names[1]).unlink()  # a script the new package ships

    assert machine.run(scope=uc.Scope.USER) == orch.EXIT_OK

    assert set(os.listdir(machine.hooks_dir)) == set(names)
    assert machine.snapshot()["hooks_backup"] == []  # nothing existed before


def test_pin9_a_missing_wrapper_directory_is_not_touched(machine: fm.Machine) -> None:
    assert machine.run(scope=uc.Scope.USER) == orch.EXIT_OK

    assert not machine.hooks_dir.exists()  # absent means absent — never deployed
    snap = machine.snapshot()
    assert snap["from"]["hooks_wrapper"] == "absent" and snap["hooks_backup"] == []
    assert "none (directory absent)" in machine.text


def test_pin9_rollback_puts_the_backup_bytes_back(machine: fm.Machine) -> None:
    names = fm.deploy_hooks(machine, differing=1)
    m = machine
    patched = (m.hooks_dir / names[0]).read_bytes()
    fm.with_system(m)

    assert m.run() == orch.EXIT_OK
    assert (m.hooks_dir / names[0]).read_bytes() != patched

    m.memory_version = "6.19.0"  # the operator runs the new binary
    assert _rollback(m) == orch.EXIT_OK

    assert (m.hooks_dir / names[0]).read_bytes() == patched
    assert stat.S_IMODE((m.hooks_dir / names[0]).stat().st_mode) == 0o755
    assert m.snapshot()["status"] == "rolled_back"


# ── pin 10: system update refused ────────────────────────────────────────────


def test_pin10_a_refused_system_update_leaves_the_system_leg_and_names_the_reason(
    machine: fm.Machine,
) -> None:
    """Drift (DR-17): ``system update`` refuses BEFORE any action — the leg is
    untouched, no restart happens, the report names the reason."""
    m = _full(machine)
    m.system_update_rc = 1
    m.system_update_stderr = (
        "install-state ↔ filesystem drift — refusing the update BEFORE any action"
    )

    assert m.run() == orch.EXIT_ROLLED_BACK

    assert m.system_version == "6.18.0"  # never moved
    assert m.restarts == 0  # the restart never ran
    assert "install-state ↔ filesystem drift" in m.text
    assert "the system leg was not changed by this step" in m.text
    # pre-flight + the refused update; the rollback did not elevate again —
    # the leg already stands where it belongs
    assert m.sudo == [
        ["sudo", "-n", "true"],
        ["sudo", "-n", str(m.console_script), "system", "update"],
    ]
    assert "(never moved)" in m.text
    snap = m.snapshot()
    assert snap["status"] == "rolled_back" and m.disk_version == "6.18.0"


# ── the plan's form ──────────────────────────────────────────────────────────


def test_when_nothing_is_to_update_the_plan_is_three_lines(machine: fm.Machine) -> None:
    m = fm.with_system(machine, version="6.19.0")
    fm.deploy_hooks(m, differing=0)
    m.dist = ("vesma", "6.19.0")
    m.memory_version = m.disk_version = "6.19.0"

    assert m.run() == orch.EXIT_OK

    assert m.out == [
        "vesma self-update — plan\n"
        "target: 6.19.0 (PyPI latest)\n"
        "everything is up to date (scope all)\n"
        "health: service vesma active; REST /health ok — http://127.0.0.1:8787/health"
    ]
    assert m.pins == [] and not m.snapshot_path.exists() and m.prompts == []


def test_a_pre_existing_condition_is_marked_and_never_triggers_a_rollback(
    machine: fm.Machine,
) -> None:
    """The service was down and REST dead BEFORE the update: no rollback."""
    m = _full(machine)
    m.service = "inactive"
    m.rest = None

    assert m.run() == orch.EXIT_OK

    plan, _, report = m.text.partition("applying — vesma")
    assert "  service vesma      inactive — PRE-EXISTING" in plan
    assert "REST /health         PRE-EXISTING" in report
    assert "PRE-EXISTING: REST /health" in report  # the final report repeats it
    snap = m.snapshot()
    assert snap["status"] == "applied"
    assert snap["health_before"] == {"service_active": False, "rest_ok": False}


def test_running_as_root_with_a_user_owned_leg_planned_is_exit_1(machine: fm.Machine) -> None:
    m = _full(machine)
    m.euid = 0

    assert m.run() == orch.EXIT_REFUSED

    assert "running as root" in m.text
    assert m.pins == [] and m.sudo == [] and not m.catalog_dir.exists()


def test_scope_all_in_a_container_without_the_bridge_refuses_before_mutations(
    machine: fm.Machine,
) -> None:
    m = _full(machine)
    m.in_container, m.host_exec = True, False

    assert m.run() == orch.EXIT_REFUSED

    assert "scope all cannot update it from here" in m.text
    assert "--scope user" in m.text
    assert m.pins == [] and m.sudo == [] and not m.catalog_dir.exists()


def test_scope_user_inside_a_container_without_the_bridge_still_updates_the_user_legs(
    machine: fm.Machine,
) -> None:
    m = _full(machine)
    m.in_container, m.host_exec = True, False

    assert m.run(scope=uc.Scope.USER) == orch.EXIT_OK

    assert m.pins == ["6.19.0"] and m.sudo == []
    assert "skipped (inside a container without distrobox-host-exec)" in m.text


def test_the_target_falls_back_to_the_cached_answer_and_is_marked_cached(
    machine: fm.Machine,
) -> None:
    machine.latest_error = OSError("no network")
    machine.cached = "6.18.5"

    assert machine.dry_run() == orch.EXIT_OK

    assert "target: 6.18.5 (cached)" in machine.text


def test_no_pypi_and_no_cache_is_exit_1(machine: fm.Machine) -> None:
    machine.latest_error = OSError("no network")

    assert machine.run() == orch.EXIT_REFUSED

    assert "cannot reach PyPI for vesma and no cached answer exists" in machine.text
    assert machine.calls == [] and machine.pins == []


def test_a_local_build_newer_than_the_published_latest_is_never_downgraded(
    machine: fm.Machine,
) -> None:
    m = fm.with_system(machine, version="6.18.0")
    m.dist = ("vesma", "6.20.0")
    m.memory_version = m.disk_version = "6.20.0"
    m.latest = "6.19.0"

    assert m.run() == orch.EXIT_OK

    assert m.pins == []  # the user CLI stays at 6.20.0
    assert "keep 6.20.0 (newer than published latest)" in m.text
    assert "\nchanges " not in m.text  # nothing moves forward: no excerpt
    # the system leg follows the RUNNING build — that is what materializes it
    assert m.system_version == "6.20.0"
    assert ["sudo", "-n", str(m.console_script), "system", "update"] in m.calls
    assert m.spawns == []  # no version change: no hand-over


def test_a_refusing_install_shape_refuses_with_the_apply_wording(
    machine: fm.Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    foreign = uc.InstallShape(
        uc.FOREIGN_VENV, machine.venv_root, machine.venv_root / uc._OWNED_VENV_MARKER
    )
    monkeypatch.setattr(uc, "_install_shape", lambda: foreign)

    assert machine.run() == orch.EXIT_REFUSED

    assert "refusing to upgrade a foreign environment" in machine.text
    assert machine.pins == [] and machine.calls == []


def test_no_installed_dist_refuses(machine: fm.Machine) -> None:
    machine.dist_missing = True

    assert machine.run() == orch.EXIT_REFUSED

    assert "no pip-installed Vesma dist was found" in machine.text
    assert machine.pins == []


def test_the_version_match_is_on_token_boundaries() -> None:
    assert orch._version_token_present("6.19.0", "vesma 6.19.0")
    for look_alike in ("vesma 6.19.01", "vesma 6.19.0rc1", "vesma 16.19.0", "vesma v6.19.0"):
        assert not orch._version_token_present("6.19.0", look_alike), look_alike


def test_the_transport_decision_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    link, venvs = tmp_path / "venv", tmp_path / "venvs"
    paths = (link, venvs, link / "bin" / "vesma", fm.UNIT)
    monkeypatch.setattr(orch, "_system_paths", lambda: paths)
    monkeypatch.setattr(orch.shutil, "which", lambda name: None)

    monkeypatch.setattr(uc, "_distrobox_context", lambda: (False, None, None))
    assert _REAL_TRANSPORT() == orch.Transport((), "local")  # a plain host

    monkeypatch.setattr(uc, "_distrobox_context", lambda: (True, "ubuntu", tmp_path))
    bridge = _REAL_TRANSPORT()
    assert bridge.reachable is False
    assert bridge.detail == "inside a container without distrobox-host-exec"

    monkeypatch.setattr(orch.shutil, "which", lambda name: "/usr/bin/distrobox-host-exec")
    assert _REAL_TRANSPORT() == orch.Transport(
        ("distrobox-host-exec",), "distrobox-host-exec (inside container)"
    )

    venvs.mkdir()  # the profile IS visible here: local, container or not
    assert _REAL_TRANSPORT() == orch.Transport((), "local")


def test_the_system_profile_is_read_through_readlink_and_ls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    def answer(argv: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        seen.append(list(argv))
        if argv[1] == "readlink":
            return subprocess.CompletedProcess(argv, 0, stdout="venv-6.18.0\n")
        return subprocess.CompletedProcess(
            argv, 0, stdout="metrics-6.18.0\nmetrics\nmcp-front\nmcp-front-6.19.0\n"
        )

    monkeypatch.setattr(orch, "_capture", answer)
    monkeypatch.setattr(orch, "_system_paths", lambda: fm_sys_paths())
    box = orch.Transport(("distrobox-host-exec",), "box")

    leg = orch._read_system(box)

    assert leg == orch.SystemLeg("installed", "6.18.0", ("mcp-front", "metrics"))
    assert seen == [
        ["distrobox-host-exec", "readlink", str(fm.ENGINE_LINK)],
        ["distrobox-host-exec", "ls", "-1", str(fm.VENVS_ROOT)],
    ]


def fm_sys_paths() -> tuple[Path, Path, Path, str]:
    return fm.ENGINE_LINK, fm.VENVS_ROOT, fm.SYSTEM_BINARY, fm.UNIT


# ── the integration leg against the REAL manager ─────────────────────────────


def test_the_integration_leg_runs_the_real_manager_end_to_end(
    machine: fm.Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A detected harness gets the pack re-deployed by the real
    ``IntegrationManager`` (no MCP leg) and the gate goes green."""
    from vesma.cli.integration import IntegrationManager

    m = machine
    (m.home / ".zcode").mkdir()  # the zcode harness is detected
    fm.use_real_integration(m, monkeypatch)

    assert m.run(scope=uc.Scope.USER) == orch.EXIT_OK

    assert _timeline(m) == ["pin 6.19.0", "spawn", "integration zcode"]
    assert "  integration          zcode ok" in m.text
    result = IntegrationManager(version="6.19.0").verify("zcode")
    assert result.stale_count == 0 and result.missing_count == 0
    assert m.snapshot()["to"]["integration"] == {"zcode": "v6.19.0"}
    assert (m.home / ".zcode" / "AGENTS.md").exists()


# ── the rollback subcommand ──────────────────────────────────────────────────


def test_rollback_without_a_snapshot_is_exit_1(machine: fm.Machine) -> None:
    assert _rollback(machine) == orch.EXIT_REFUSED

    assert "there is no self-update snapshot" in machine.text
    assert machine.pins == []


def test_rollback_when_already_rolled_back_is_exit_1(machine: fm.Machine) -> None:
    m = _full(machine)
    m.rest_dead_versions = {"6.19.0"}
    assert m.run() == orch.EXIT_ROLLED_BACK  # the auto-rollback did it
    pins = list(m.pins)

    assert _rollback(m) == orch.EXIT_REFUSED

    assert "already rolled back" in m.text
    assert m.pins == pins  # nothing moved again


def test_rollback_refuses_a_user_cli_on_a_foreign_version(machine: fm.Machine) -> None:
    m = _full(machine)
    assert m.run() == orch.EXIT_OK
    m.memory_version = "6.99.0"

    assert _rollback(m) == orch.EXIT_REFUSED

    assert (
        "the user CLI stands at 6.99.0 — neither 6.19.0 (after the update) nor 6.18.0 (before it)"
    ) in " ".join(m.text.split())
    assert m.pins == ["6.19.0"]


def test_rollback_refuses_a_system_profile_on_a_foreign_version(machine: fm.Machine) -> None:
    m = _full(machine)
    assert m.run() == orch.EXIT_OK
    m.memory_version, m.system_version = "6.19.0", "6.99.0"

    assert _rollback(m) == orch.EXIT_REFUSED

    assert (
        "the system profile stands at 6.99.0 — neither 6.19.0 (after the update) nor 6.18.0 "
        "(where the rollback brings it)"
    ) in " ".join(m.text.split())
    assert m.pins == ["6.19.0"]


def test_rollback_refuses_a_pack_on_a_foreign_stamp(machine: fm.Machine) -> None:
    m = _full(machine)
    assert m.run() == orch.EXIT_OK
    m.memory_version, m.integration = "6.19.0", {"zcode": {"deployed": "6.99.0"}}

    assert _rollback(m) == orch.EXIT_REFUSED

    assert (
        "the integration pack for zcode stands at v6.99.0 — neither v6.19.0 (after the update) "
        "nor v6.18.0 (the pack the rollback deploys)"
    ) in " ".join(m.text.split())
    assert m.pins == ["6.19.0"]


def test_rollback_dry_run_prints_the_plan_and_changes_nothing(machine: fm.Machine) -> None:
    m = _full(machine)
    assert m.run() == orch.EXIT_OK
    m.memory_version = "6.19.0"
    before = fm.tree(m.home)
    m.out.clear()

    assert _rollback(m, yes=False, dry_run=True) == orch.EXIT_OK

    assert "vesma self-update — rollback plan (dry-run)" in m.text
    assert "update on record: 6.18.0 → 6.19.0 — back to the state before it" in m.text
    assert "re-materialized from PyPI (network needed)" in m.text
    assert "  1. user CLI             6.19.0 → 6.18.0" in m.text
    assert "  2. hand-over            continue in vesma 6.18.0" in m.text
    assert "  3. integration          update: zcode" in m.text
    assert "  4. hooks wrapper        restore 1 file(s) from the backup" in m.text
    assert "exit codes: 0 rolled back · 1 refused · 3 ROLLBACK INCOMPLETE" in m.text
    assert fm.tree(m.home) == before
    assert m.pins == ["6.19.0"] and len(m.spawns) == 1


def test_rollback_without_yes_in_a_non_tty_prints_the_plan_only(machine: fm.Machine) -> None:
    m = _full(machine)
    assert m.run() == orch.EXIT_OK
    m.memory_version = "6.19.0"
    m.out.clear()

    assert _rollback(m, yes=False) == orch.EXIT_OK

    assert "re-run with --yes to roll back" in m.text
    assert m.prompts == [] and m.pins == ["6.19.0"]


def test_rollback_yes_hands_over_to_the_old_binary_and_exits_0(machine: fm.Machine) -> None:
    m = _full(machine)
    assert m.run() == orch.EXIT_OK
    m.memory_version = "6.19.0"  # the operator runs the new binary
    script = str(m.console_script)
    m.out.clear()

    assert _rollback(m) == orch.EXIT_OK

    assert m.pins == ["6.19.0", "6.18.0"]
    assert m.spawns[-1] == [script, "self-update", "--yes"]  # the old binary resumes
    assert m.system_version == "6.18.0" and m.disk_version == "6.18.0"
    assert m.integration == {"zcode": {"deployed": "6.18.0"}}
    assert m.restarts == 2
    assert m.snapshot()["status"] == "rolled_back"
    assert "rolled back — the installation is at 6.18.0 again" in m.text


def test_rollback_in_tty_asks_before_touching_anything(machine: fm.Machine) -> None:
    m = _full(machine)
    assert m.run() == orch.EXIT_OK
    m.memory_version, m.tty, m.confirm_answer = "6.19.0", True, False
    m.out.clear()

    assert _rollback(m, yes=False) == orch.EXIT_OK

    assert m.prompts == ["Roll back to the state before the last update?"]
    assert "aborted — nothing was changed" in m.text
    assert m.pins == ["6.19.0"]


def test_rollback_of_a_mixed_start_says_the_system_leg_follows_the_user_cli(
    machine: fm.Machine,
) -> None:
    """user CLI 6.18.0 but system 6.17.0 before the update: the system leg can
    only come back to 6.18.0 — a vesma 6.17.0 binary does not exist. The plan
    says so, the drive ends ``rolled_back`` with the leg on 6.18.0."""
    m = _full(machine)
    m.system_version = "6.17.0"
    assert m.run() == orch.EXIT_OK
    m.memory_version = "6.19.0"
    m.out.clear()

    assert _rollback(m, dry_run=True) == orch.EXIT_OK

    assert (
        "6.18.0 — re-materialized from PyPI (network needed); not 6.17.0, its revision before "
        "the update — only a vesma 6.18.0 binary exists to rebuild it"
    ) in " ".join(m.text.split())

    assert _rollback(m) == orch.EXIT_OK

    assert m.system_version == "6.18.0" and m.disk_version == "6.18.0"
    assert m.snapshot()["status"] == "rolled_back"
    assert "back to 6.18.0, not to 6.17.0 where it stood before the update" in m.text


def test_rollback_incomplete_when_the_old_binary_cannot_be_pinned_back(
    machine: fm.Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    m = _full(machine)
    monkeypatch.setattr(uc, "_pep668_externally_managed", lambda: False)  # a stable command
    assert m.run() == orch.EXIT_OK
    m.memory_version, m.pip_rc = "6.19.0", 1
    m.out.clear()

    assert _rollback(m) == orch.EXIT_ROLLBACK_INCOMPLETE

    assert m.snapshot()["status"] == "rollback_failed"
    assert "ROLLBACK INCOMPLETE" in m.text and "pip could not pin" in m.text
    # the exact manual command — the pip leg `apply` would run
    assert f"    {sys.executable} -m pip install vesma==6.18.0" in m.text
    # nothing else was touched: the hand-over never happened
    assert m.system_version == "6.19.0" and len(m.spawns) == 1


def test_a_rollback_that_did_not_complete_resumes_on_the_next_call(machine: fm.Machine) -> None:
    m = _full(machine)
    assert m.run() == orch.EXIT_OK
    m.memory_version, m.pip_rc = "6.19.0", 1
    assert _rollback(m) == orch.EXIT_ROLLBACK_INCOMPLETE
    assert m.snapshot()["status"] == "rollback_failed"

    m.pip_rc, m.out = 0, []
    assert _rollback(m) == orch.EXIT_OK

    assert m.snapshot()["status"] == "rolled_back"
    assert m.system_version == "6.18.0"


def test_an_update_whose_reconciliation_failed_stays_resumable_and_exits_1(
    machine: fm.Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pip succeeded, the manifest reconciliation did not: the engine IS
    upgraded, the rest waits — exit 1, status ``user_cli_applied``."""
    m = _full(machine)

    def unreconciled(console: object, target: str, *, verbose: bool = False) -> uc.UserCliPin:
        return uc.UserCliPin("vesma", "6.18.0", target, 0, reconciled=False)

    monkeypatch.setattr(uc, "pin_user_cli", unreconciled)

    assert m.run() == orch.EXIT_REFUSED

    snap = m.snapshot()
    assert snap["status"] == "user_cli_applied"
    assert snap["failure"] is not None and "manifest reconciliation" in snap["failure"]
    assert m.spawns == []  # nothing else was touched

    # the next run (now the new binary) continues the plan without a prompt
    monkeypatch.setattr(uc, "pin_user_cli", m.pin)
    m.disk_version = m.memory_version = "6.19.0"
    m.out.clear()

    assert m.run(yes=False) == orch.EXIT_OK

    assert m.snapshot()["status"] == "applied"
    assert m.pins == []  # the user CLI is not pinned again


def test_a_failing_integration_step_rolls_the_update_back(machine: fm.Machine) -> None:
    m = _full(machine)
    m.integration_error = OSError("read-only file system")

    assert m.run() == orch.EXIT_ROLLED_BACK

    assert "the integration pack could not be updated for zcode" in m.text
    assert m.pins == ["6.19.0", "6.18.0"]
    assert m.sudo == [["sudo", "-n", "true"]]  # the system step was never reached
    assert m.system_version == "6.18.0"
    assert m.snapshot()["status"] == "rolled_back"


# ── flows the first real execution added ────────────────────────────────────


def test_the_plan_matches_the_contract_form(machine: fm.Machine) -> None:
    """The plan of the contract's own example — a 6.18.0 installation with
    every leg stale and 6.19.0 on PyPI: layout, columns, wording, step order."""
    m = _full(machine)
    script = str(m.console_script)

    assert m.dry_run() == orch.EXIT_OK

    assert m.out == [
        "\n".join(
            [
                "vesma self-update — plan (dry-run)",
                "target: 6.19.0 (PyPI latest)",
                "",
                "inventory",
                row("component", "current", "target", "action"),
                row("user CLI", "6.18.0", "6.19.0", "update"),
                row(
                    "system profile",
                    "6.18.0",
                    "6.19.0",
                    "update (sudo) — components: mcp-front, metrics",
                ),
                row("service vesma", "active", "restart", "(sudo)"),
                row(
                    "integration zcode", "stale (v6.7.0)", "v6.19.0", "update — 1 stale, 0 missing"
                ),
                row(
                    "hooks wrapper",
                    "stale (differs)",
                    "6.19.0",
                    "refresh from package — 1 of 2 files",
                ),
                "",
                "health before update",
                f"  {'service vesma':<19}active",
                f"  {'REST /health':<19}ok — http://127.0.0.1:8787/health",
                "",
                "elevation",
                f"  sudo -n {script} system update",
                "  transport: local",
                "  (not probed in dry-run)",
                "",
                "changes 6.18.0 → 6.19.0 (CHANGELOG @ v6.19.0)",
                "  ## [6.19.0] — 2026-12-11",
                "",
                "  ### Fixed",
                "",
                "  - plan first",
                "",
                "steps (in order)",
                "  1. snapshot             ~/.local/share/vesma/self-update/snapshot.json",
                "  2. user CLI             6.18.0 → 6.19.0",
                "  3. hand-over            continue in vesma 6.19.0",
                "  4. integration          update: zcode",
                "  5. hooks wrapper        refresh 1 file — backup in the snapshot",
                f"  6. system profile       sudo -n {script} system update",
                "  7. service              sudo -n systemctl restart vesma.service",
                "  8. gates                user-cli-version, integration, hooks-wrapper, "
                f"system-version, service-active, REST /health {orch._REST_TIMES}",
                "rollback: vesma self-update rollback (automatic when any gate degrades)",
            ]
        )
    ]


def test_a_plan_that_waited_for_a_confirmation_is_never_applied_stale(
    machine: fm.Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the operator read the plan, the timer's run finished an update:
    applying the stale plan would record a wrong ``from`` — refused instead."""
    import typer

    m = _full(machine)

    def another_run_finished(prompt: str, **kwargs: object) -> bool:
        assert prompt == "Apply the plan?" and m.pins == []  # plan on screen, no pin yet
        _seed_snapshot(m, json.dumps(_doc(m)))  # …and now another run's record exists
        return True

    monkeypatch.setattr(typer, "confirm", another_run_finished)
    m.tty = True

    assert m.run(yes=False) == orch.EXIT_REFUSED

    assert "another `vesma self-update` run finished while this plan waited" in m.text
    assert "nothing was changed — re-run to plan against the current state" in m.text
    assert m.pins == [] and m.spawns == []


def test_a_new_plan_says_it_replaces_the_record_of_an_incomplete_rollback(
    machine: fm.Machine,
) -> None:
    m = _full(machine)
    _seed_snapshot(m, json.dumps(_doc(m, status="rollback_failed", failure="system profile: …")))

    assert m.dry_run() == orch.EXIT_OK

    assert (
        "note: the last update ended ROLLBACK INCOMPLETE — applying this plan replaces its "
        "record; `vesma self-update rollback` resumes that rollback instead"
    ) in m.text
    # a real run is not trapped behind the old record: it starts a fresh update
    assert m.run() == orch.EXIT_OK
    assert m.snapshot()["status"] == "applied"


def test_a_broken_binary_without_a_version_change_fails_without_rolling_anything_back(
    machine: fm.Machine,
) -> None:
    """A local build ahead of PyPI whose console script is broken: the start
    gate fails, nothing was applied — so nothing is "rolled back"."""
    m = fm.with_system(machine, version="6.18.0")
    m.dist = ("vesma", "6.20.0")
    m.memory_version = m.disk_version = "6.20.0"
    m.latest = "6.19.0"
    m.broken_versions = {"6.20.0"}

    assert m.run() == orch.EXIT_REFUSED

    assert "start gate failed" in m.text and "nothing was changed" in m.text
    assert "rolling back" not in m.text
    assert m.pins == [] and m.spawns == [] and m.restarts == 0
    assert m.system_version == "6.18.0"
    snap = m.snapshot()
    assert snap["status"] == "failed" and snap["steps"] == [{"name": "user_cli", "state": "failed"}]


def test_a_broken_console_script_with_a_version_change_rolls_the_pin_back(
    machine: fm.Machine,
) -> None:
    """The pin-back of a start-gate failure: only the user CLI moved, so only
    it comes back — the pack, the wrapper and the profile are left alone."""
    m = _full(machine)
    m.broken_versions = {"6.19.0"}

    assert m.run() == orch.EXIT_ROLLED_BACK

    assert m.pins == ["6.19.0", "6.18.0"]
    assert "start gate failed" in m.text
    assert "  system profile       6.18.0 (never moved)" in m.text
    assert m.sudo == [["sudo", "-n", "true"]]  # the probe only: no update, no restart
    assert m.system_version == "6.18.0" and m.restarts == 0
    # the plan said "update: zcode" — the update never got there
    assert "  integration zcode    v6.7.0 (never moved)" in m.text
    assert m.integration == {"zcode": {"deployed": "6.7.0"}}
    assert m.snapshot()["status"] == "rolled_back"


def test_rollback_refuses_when_the_system_leg_cannot_be_rebuilt_from_here(
    machine: fm.Machine,
) -> None:
    m = _full(machine)
    assert m.run() == orch.EXIT_OK
    m.memory_version, m.in_container, m.host_exec = "6.19.0", True, False

    assert _rollback(m) == orch.EXIT_REFUSED

    assert "inside a container without distrobox-host-exec — the rollback cannot rebuild it" in (
        " ".join(m.text.split())
    )
    assert "run `vesma self-update rollback` on the HOST (in a terminal)" in m.text
    assert m.pins == ["6.19.0"]  # nothing moved
    assert m.snapshot()["status"] == "applied"


def test_a_cancelled_password_prompt_is_exit_1_before_mutations(machine: fm.Machine) -> None:
    m = _full(machine)
    m.sudo_rc, m.tty, m.password_ok = 1, True, False

    assert m.run() == orch.EXIT_REFUSED

    assert m.inherit_calls == [["sudo", "true"]]  # exactly one retry
    assert "the password prompt was cancelled or failed" in m.text
    assert m.pins == [] and m.spawns == [] and not m.catalog_dir.exists()


def test_the_wrapper_is_re_checked_by_the_new_binary_and_left_alone_when_unchanged(
    machine: fm.Machine,
) -> None:
    """Current before the update: the plan can only promise a re-check — only
    the new binary knows whether its package ships other scripts."""
    m = _full(machine)
    fm.deploy_hooks(machine, differing=0)

    assert m.run(scope=uc.Scope.USER) == orch.EXIT_OK

    assert (
        row(
            "hooks wrapper",
            "current",
            "6.19.0",
            "re-check in 6.19.0 — refresh only if the scripts changed",
        )
        in m.text
    )
    assert "  hooks wrapper        current — nothing to refresh" in m.text
    assert "hooks refresh" not in m.log and m.snapshot()["hooks_backup"] == []


def test_without_a_system_profile_scope_all_never_elevates(machine: fm.Machine) -> None:
    m = machine

    assert m.run() == orch.EXIT_OK

    assert m.sudo == [] and m.restarts == 0
    assert row("system profile", "not installed", "—", "none") in m.text
    assert row("service vesma", "not installed", "—", "none") in m.text
    snap = m.snapshot()
    assert (
        snap["scope"] == "all" and snap["from"]["system"] is None and snap["to"]["system"] is None
    )
    assert "system profile" not in m.timeline()


def test_verbose_reaches_the_pip_leg_and_survives_the_hand_over(machine: fm.Machine) -> None:
    """``--verbose`` reaches both pip legs and both hand-overs — the one of the
    update and the one of the rollback subcommand (the automatic rollback of a
    failed update needs no second hand-over: it runs in the supervisor)."""
    m = _full(machine)

    assert orch.run(scope=uc.Scope.ALL, yes=True, dry_run=False, verbose=True) == orch.EXIT_OK

    assert m.pin_verbose == [True] and m.spawns[0][-1] == "--verbose"

    m.memory_version = "6.19.0"  # the operator now runs the new binary

    assert orch.rollback(yes=True, dry_run=False, verbose=True) == orch.EXIT_OK

    assert m.pin_verbose == [True, True]
    assert [spawn[-1] for spawn in m.spawns] == ["--verbose", "--verbose"]


def test_the_hand_over_child_carries_the_scope_of_its_run(machine: fm.Machine) -> None:
    """The child gets the scope its run was confirmed with — never more. After
    a ``--scope user`` update the profile is still behind; the next full-scope
    run moves it in-process (the user CLI no longer changes: no child at all)."""
    m = _full(machine)
    script = str(m.console_script)

    assert m.run(scope=uc.Scope.USER) == orch.EXIT_OK
    assert m.spawns == [[script, "self-update", "--yes", "--scope", "user"]]
    assert m.system_version == "6.18.0"

    assert m.run() == orch.EXIT_OK

    assert len(m.spawns) == 1  # no version change, no hand-over
    assert m.system_version == "6.19.0" and m.restarts == 1
