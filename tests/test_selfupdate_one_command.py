"""Command-surface pins of the one-command self-update (card 59644749).

What ``vesma self-update …`` does at the CLI: the bare command, its flags
(``--yes`` / ``-y``, ``--dry-run``, ``--scope``, ``--verbose``), the
``rollback`` subcommand, the exit codes as a shell sees them, the help texts
— and the promise that the deprecated flag forms still take their old road
and never reach the orchestrator.

The engine behind is the fake machine of ``tests/_selfupdate_machine.py``:
a real ``subprocess.run`` and a real ``urlopen`` raise, HOME is a tmp path.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import tests._selfupdate_machine as fm
import vesma.cli.self_update_orchestrator as orch
import vesma.cli.update_cmd as uc
from vesma.cli.main import app
from vesma.updates import UpdateInfo

runner = CliRunner()

_REAL_PIN = uc.pin_user_cli
_INSTALLED = "5.1.1"
_LATEST = "9.9.9"


@pytest.fixture(autouse=True)
def _nothing_real(monkeypatch: pytest.MonkeyPatch) -> None:
    fm.forbid_real_effects(monkeypatch)


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> fm.Machine:
    return fm.Machine(home=tmp_path / "home").install(monkeypatch)


def _full(m: fm.Machine) -> fm.Machine:
    """Every leg present and stale: 6.18.0 → 6.19.0 everywhere."""
    fm.with_system(m)
    fm.deploy_hooks(m, differing=1)
    m.integration = {"zcode": {"deployed": "6.7.0"}}
    return m


def _invoke(*args: str) -> Any:
    result = runner.invoke(app, ["self-update", *args])
    assert result.exception is None or isinstance(result.exception, SystemExit), (
        f"the command crashed: {result.exception!r}"
    )
    return result


class _SupervisorDied(BaseException):
    """The test process "dies" with its child — a power loss mid-hand-over."""


def _crash_machine(m: fm.Machine) -> None:
    """A supervisor that died right after its hand-over (a power loss)."""
    m.child_crash = _SupervisorDied()
    with pytest.raises(_SupervisorDied):
        m.run()


# ── the bare command ─────────────────────────────────────────────────────────


def test_bare_without_yes_in_a_non_tty_prints_the_plan_and_applies_nothing(
    machine: fm.Machine,
) -> None:
    m = _full(machine)

    result = _invoke()

    assert result.exit_code == 0, result.output
    assert result.output.startswith("vesma self-update — plan\ntarget: 6.19.0 (PyPI latest)\n")
    assert "steps (in order)" in result.output
    assert "re-run with --yes to apply" in result.output
    assert m.prompts == []
    assert m.pins == [] and m.spawns == [] and m.sudo == []
    assert not machine.catalog_dir.exists()


def test_bare_in_a_tty_asks_before_applying_the_plan(machine: fm.Machine) -> None:
    m = _full(machine)
    m.tty, m.confirm_answer = True, False

    declined = _invoke()

    assert declined.exit_code == 0
    assert m.prompts == ["Apply the plan?"]
    assert "aborted — nothing was changed" in declined.output
    assert m.pins == [] and not m.catalog_dir.exists()

    m.confirm_answer = True

    accepted = _invoke()

    assert accepted.exit_code == 0, accepted.output
    assert m.prompts == ["Apply the plan?", "Apply the plan?"]
    assert m.pins == ["6.19.0"]
    assert m.snapshot()["status"] == "applied"


def test_short_y_alias_applies_without_prompt_or_hint(machine: fm.Machine) -> None:
    m = _full(machine)

    result = _invoke("-y", "--scope", "user")

    assert result.exit_code == 0, result.output
    assert m.prompts == [] and m.pins == ["6.19.0"]
    # `-y` is the first-class short form now — nothing deprecated about it
    assert "deprecated" not in result.stderr
    assert "[deprecated]" not in result.output


def test_yes_alone_carries_no_deprecation_hint(machine: fm.Machine) -> None:
    result = _invoke("--yes", "--dry-run")

    assert result.exit_code == 0, result.output
    assert "deprecated" not in result.stderr


def test_bare_with_nothing_to_do_prints_three_lines_and_never_prompts(
    machine: fm.Machine,
) -> None:
    m = fm.with_system(machine, version="6.19.0")
    m.dist = ("vesma", "6.19.0")
    m.memory_version = m.disk_version = "6.19.0"
    m.tty = True  # a terminal would be asked — there is nothing to ask

    result = _invoke()

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "vesma self-update — plan",
        "target: 6.19.0 (PyPI latest)",
        "everything is up to date (scope all)",
        "health: service vesma active; REST /health ok — http://127.0.0.1:8787/health",
    ]
    assert m.prompts == [] and m.pins == [] and not m.catalog_dir.exists()


def test_dry_run_prints_the_plan_only_and_is_byte_stable(machine: fm.Machine) -> None:
    m = _full(machine)

    first, second = _invoke("--dry-run"), _invoke("--dry-run")

    assert first.exit_code == 0 and second.exit_code == 0
    assert first.output.startswith("vesma self-update — plan (dry-run)\n")
    assert first.output == second.output
    assert m.pins == [] and m.sudo == [] and not m.catalog_dir.exists()


def test_root_flags_map_onto_the_engine_call(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(orch, "run", lambda **kwargs: calls.append(kwargs) or 0)
    all_flags = dict(scope=uc.Scope.ALL, yes=False, dry_run=False, verbose=False)

    cases = [
        ([], all_flags),
        (["--yes"], {**all_flags, "yes": True}),
        (["--scope", "user"], {**all_flags, "scope": uc.Scope.USER}),
        (["--scope=all"], all_flags),
        (
            ["--scope", "user", "--dry-run", "--verbose"],
            dict(scope=uc.Scope.USER, yes=False, dry_run=True, verbose=True),
        ),
    ]
    for argv, expected in cases:
        result = _invoke(*argv)

        assert result.exit_code == 0, (argv, result.output)
        assert calls.pop() == expected, argv


# ── scope user and elevation (the timer unit's promise) ──────────────────────


def test_yes_scope_user_never_produces_a_sudo_argv(machine: fm.Machine) -> None:
    """A stale system profile IS there — the timer's form still never elevates,
    never restarts, and hands the same scope to the new binary."""
    m = _full(machine)
    script = str(m.console_script)

    result = _invoke("--yes", "--scope=user")

    assert result.exit_code == 0, result.output
    assert m.sudo == []
    assert all("sudo" not in call for call in m.calls)
    assert m.system_version == "6.18.0" and m.restarts == 0
    assert m.spawns == [[script, "self-update", "--yes", "--scope", "user"]]
    assert m.snapshot()["status"] == "applied"
    assert "skipped (--scope user)" in result.output


def test_the_timer_unit_form_runs_the_one_command_flow_through_the_real_pin_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shipped ExecStart (`vesma self-update --yes --scope=user`) end to
    end: the CLI → the engine → the REAL ``pin_user_cli`` → the pip leg. Only
    the subprocess seam is answered by hand."""
    m = fm.Machine(home=tmp_path / "home").install(monkeypatch)
    monkeypatch.setattr(uc, "pin_user_cli", _REAL_PIN)  # the real pip leg
    # the real pin core re-detects the dist after pip ran: answer from the disk
    monkeypatch.setattr(uc, "detect_installed_dist", lambda: ("vesma", m.disk_version))
    monkeypatch.setattr(uc, "_pep668_externally_managed", lambda: False)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], timeout: int = 900) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[-1] == "--version":
            return subprocess.CompletedProcess(cmd, 0, stdout=f"vesma {m.disk_version}\n")
        m.disk_version = "6.19.0"  # what pip just put on disk
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(uc, "_run_cmd", fake_run)
    script = str(m.console_script)

    result = _invoke("--yes", "--scope=user")

    assert result.exit_code == 0, result.output
    # the owned-venv pin: an exact version, in place — no --user, no --upgrade
    pip = [cmd for cmd in calls if cmd[1:4] == ["-m", "pip", "install"]]
    assert pip == [[sys.executable, "-m", "pip", "install", "vesma==6.19.0"]]
    assert m.spawns == [[script, "self-update", "--yes", "--scope", "user"]]
    assert m.sudo == []
    history = json.loads((m.home / ".local/share/vesma/update-history.json").read_text())
    assert history[0]["from"] == "6.18.0" and history[0]["rc"] == 0
    snap = m.snapshot()
    assert snap["status"] == "applied" and snap["scope"] == "user"
    assert "✓ pip: vesma 6.18.0 → 6.19.0" in result.output  # the quiet summary line
    assert "done — every required gate is green (6.18.0 → 6.19.0)" in result.output


def test_elevation_unavailable_is_exit_1_before_any_mutation(machine: fm.Machine) -> None:
    m = _full(machine)
    m.sudo_rc = 1

    result = _invoke("--yes")

    assert result.exit_code == 1
    assert "elevation is not available" in result.output and "nothing was changed" in result.output
    assert "--scope user" in result.output and "on the HOST in a terminal" in result.output
    assert m.pins == [] and m.spawns == [] and not m.catalog_dir.exists()


def _rest_dead_after_the_new_release(m: fm.Machine) -> None:
    m.rest_dead_versions = {"6.19.0"}


def _and_no_way_back_for_the_system_leg(m: fm.Machine) -> None:
    _rest_dead_after_the_new_release(m)
    m.system_update_script = [0, 1]


def _no_pip_dist(m: fm.Machine) -> None:
    m.dist_missing = True


@pytest.mark.parametrize(
    ("arrange", "expected"),
    [
        (None, 0),  # applied
        (_rest_dead_after_the_new_release, 2),  # applied, then auto-rolled back
        (_and_no_way_back_for_the_system_leg, 3),  # ROLLBACK INCOMPLETE
        (_no_pip_dist, 1),  # refused before any change
    ],
)
def test_exit_codes_reach_the_shell(machine: fm.Machine, arrange: Any, expected: int) -> None:
    m = _full(machine)
    if arrange is not None:
        arrange(m)

    result = _invoke("--yes")

    assert result.exit_code == expected, result.output


# ── validation ───────────────────────────────────────────────────────────────


def test_scope_accepts_only_user_or_all(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(orch, "run", lambda **kwargs: calls.append(kwargs) or 0)

    result = _invoke("--yes", "--scope=binaries")

    # a malformed command line is a usage error (the CLI-wide convention)
    assert result.exit_code == 2
    assert "Invalid value for '--scope'" in result.stderr
    assert "'user', 'all'" in result.stderr
    assert calls == []  # the engine is never entered


def test_dry_run_cannot_ride_along_with_a_legacy_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(orch, "run", lambda **kwargs: calls.append(kwargs) or 0)
    monkeypatch.setattr(uc, "_legacy_flag_dispatch", lambda *a, **kw: calls.append(kw))

    result = _invoke("--dry-run", "--check")

    assert result.exit_code == 1
    assert "--dry-run cannot be combined with the deprecated flag forms" in result.output
    assert calls == []  # neither road is taken: the combination is refused


def test_a_corrupted_snapshot_is_exit_1_and_changes_nothing(machine: fm.Machine) -> None:
    m = _full(machine)
    m.catalog_dir.mkdir(parents=True)
    m.snapshot_path.write_text("{not json", encoding="utf-8")

    result = _invoke("--yes")

    assert result.exit_code == 1
    assert "REFUSED — the self-update snapshot" in result.output
    assert m.pins == [] and m.sudo == []
    assert m.snapshot_path.read_text(encoding="utf-8") == "{not json"


def test_a_bare_re_run_resumes_an_unfinished_update_without_asking(machine: fm.Machine) -> None:
    m = _full(machine)
    _crash_machine(m)
    assert m.snapshot()["status"] == "user_cli_applied"
    m.child_crash = None
    m.memory_version = "6.19.0"  # the re-run IS the new binary

    result = _invoke()

    assert result.exit_code == 0, result.output
    assert "resuming the unfinished update (snapshot status: user_cli_applied)" in result.output
    assert m.prompts == [] and m.pins == ["6.19.0"]
    assert m.snapshot()["status"] == "applied"


# ── the deprecated flag forms keep their old road ────────────────────────────


def _legacy_report_seams(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The check report's seams — no network, a deterministic report."""

    def info() -> UpdateInfo:
        return UpdateInfo(
            installed=_INSTALLED,
            latest=_LATEST,
            dist="vesma-memory-server",
            update_available=True,
            checked_at=datetime.now(UTC).isoformat(),
        )

    monkeypatch.setattr(uc, "detect_installed_dist", lambda: ("vesma", _INSTALLED))
    monkeypatch.setattr(uc, "check_for_update", lambda settings=None, **kw: info())
    monkeypatch.setattr(uc, "family_latest", lambda: _LATEST)
    monkeypatch.setattr(uc, "fetch_latest", lambda dist: _LATEST)
    monkeypatch.setattr(uc, "_install_shape", lambda: uc.InstallShape(uc.USER_SITE))
    monkeypatch.setattr(uc, "_prod_venv_bases", lambda: (tmp_path / "no-such-share",))
    monkeypatch.setattr("shutil.which", lambda name: None)


def _no_orchestrator(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def forbidden(**kwargs: Any) -> int:  # pragma: no cover — guarded by the assertion
        calls.append(kwargs)
        return 99

    monkeypatch.setattr(orch, "run", forbidden)
    return calls


def test_check_flag_still_prints_its_report_with_the_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _legacy_report_seams(monkeypatch, tmp_path)
    orchestrator = _no_orchestrator(monkeypatch)

    result = _invoke("--check")

    assert result.exit_code == 0, result.output
    assert (
        "[deprecated] `vesma self-update --check` is deprecated — use: vesma self-update check"
        in (result.stderr)
    )
    assert "UPDATE AVAILABLE" in result.output
    assert "[deprecated]" not in result.stdout
    assert orchestrator == []


def test_check_with_yes_keeps_the_old_precedence_and_the_old_apply_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--check --yes` applied BEFORE the contract (`--yes` won) — it still
    does, with the old hint, and never touches the one-command flow."""
    _legacy_report_seams(monkeypatch, tmp_path)
    orchestrator = _no_orchestrator(monkeypatch)
    recorded: list[list[str]] = []
    monkeypatch.setattr(
        uc,
        "_run_cmd",
        lambda cmd, timeout=900: (
            recorded.append(list(cmd))
            or subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        ),
    )

    result = _invoke("--check", "--yes")

    assert result.exit_code == 0, result.output
    assert (
        "[deprecated] `vesma self-update --yes` is deprecated — use: vesma self-update apply"
        in (result.stderr)
    )
    assert recorded and "vesma" in recorded[0]  # the pip upgrade ran
    assert "restart clients" in result.output
    assert orchestrator == []


def test_to_flag_still_pins_through_the_old_apply_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _legacy_report_seams(monkeypatch, tmp_path)
    orchestrator = _no_orchestrator(monkeypatch)
    recorded: list[list[str]] = []
    monkeypatch.setattr(
        uc,
        "_run_cmd",
        lambda cmd, timeout=900: (
            recorded.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        ),
    )

    result = _invoke("--yes", "--to", "5.1.0")

    assert result.exit_code == 0, result.output
    assert "vesma==5.1.0" in recorded[0] and "--upgrade" not in recorded[0]
    assert orchestrator == []


def test_timer_flags_keep_their_dispatch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _legacy_report_seams(monkeypatch, tmp_path)
    orchestrator = _no_orchestrator(monkeypatch)
    installed: list[object] = []
    removed: list[object] = []
    monkeypatch.setattr(uc, "_install_timer", lambda console: installed.append(console))
    monkeypatch.setattr(uc, "_uninstall_timer", lambda console: removed.append(console))

    assert _invoke("--install-timer").exit_code == 0
    assert _invoke("--uninstall-timer").exit_code == 0
    assert len(installed) == 1 and len(removed) == 1
    assert orchestrator == []


def test_vesma_update_legacy_flags_still_delegate_to_the_old_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Units installed before the rename call ``vesma update --check``."""
    _legacy_report_seams(monkeypatch, tmp_path)
    orchestrator = _no_orchestrator(monkeypatch)

    result = runner.invoke(app, ["update", "--check"])

    assert result.exit_code == 0, result.output
    assert "UPDATE AVAILABLE" in result.output
    assert orchestrator == []


# ── help ─────────────────────────────────────────────────────────────────────


def test_help_lists_the_one_command_flags_and_the_rollback_subcommand() -> None:
    result = _invoke("--help")

    assert result.exit_code == 0
    for flag in ("--yes", "-y", "--dry-run", "--verbose", "--scope"):
        assert flag in result.output, flag
    assert "<user|all>" in result.output  # the enum's metavar as rich renders it
    assert "all (default)" in result.output
    for subcommand in ("rollback", "check", "apply", "timer", "components"):
        assert subcommand in result.output, subcommand
    # the deprecated flags stay hidden options: named ONCE, in the note
    assert result.output.count("--check") == 1
    assert result.output.count("--install-timer") == 1
    assert result.output.count("--uninstall-timer") == 1
    assert "Exit codes:" in result.output and "ROLLBACK INCOMPLETE" in result.output
    assert "--help" in result.output and "-h" in result.output  # both spellings


def test_rollback_help() -> None:
    result = _invoke("rollback", "--help")

    assert result.exit_code == 0
    for flag in ("--yes", "-y", "--dry-run", "--verbose"):
        assert flag in result.output, flag
    assert "ROLLBACK INCOMPLETE" in result.output
    assert "re-materialized from PyPI" in result.output
    assert "Exit codes" in result.output


def test_apply_help_says_it_is_the_low_level_primitive() -> None:
    result = _invoke("apply", "--help")

    assert result.exit_code == 0
    assert "Low-level primitive" in result.output
    assert "one-command door" in result.output
    assert "downgrade works" in result.output


# ── the rollback subcommand ──────────────────────────────────────────────────


def test_rollback_flags_map_onto_the_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(orch, "rollback", lambda **kwargs: calls.append(kwargs) or 0)

    for argv, expected in (
        ([], dict(yes=False, dry_run=False, verbose=False)),
        (["--yes"], dict(yes=True, dry_run=False, verbose=False)),
        (["-y", "--verbose"], dict(yes=True, dry_run=False, verbose=True)),
        (["--dry-run"], dict(yes=False, dry_run=True, verbose=False)),
    ):
        result = _invoke("rollback", *argv)

        assert result.exit_code == 0, (argv, result.output)
        assert calls.pop() == expected, argv


def test_rollback_without_a_snapshot_is_exit_1(machine: fm.Machine) -> None:
    result = _invoke("rollback", "--yes")

    assert result.exit_code == 1
    assert "there is no self-update snapshot" in result.output


def test_rollback_dry_run_then_yes(machine: fm.Machine) -> None:
    m = _full(machine)
    assert _invoke("--yes").exit_code == 0
    m.memory_version = "6.19.0"

    plan = _invoke("rollback", "--dry-run")

    assert plan.exit_code == 0, plan.output
    assert "vesma self-update — rollback plan (dry-run)" in plan.output
    assert m.pins == ["6.19.0"]  # nothing moved

    applied = _invoke("rollback")

    assert applied.exit_code == 0, applied.output  # no --yes, no terminal: the plan only
    assert "re-run with --yes to roll back" in applied.output
    assert m.pins == ["6.19.0"]

    done = _invoke("rollback", "--yes")

    assert done.exit_code == 0, done.output
    assert m.snapshot()["status"] == "rolled_back"
    assert "rolled back — the installation is at 6.18.0 again" in done.output

    again = _invoke("rollback", "--yes")

    assert again.exit_code == 1
    assert "already rolled back" in again.output


def test_rollback_exit_3_when_incomplete(machine: fm.Machine) -> None:
    m = _full(machine)
    assert _invoke("--yes").exit_code == 0
    m.memory_version, m.pip_rc = "6.19.0", 1

    result = _invoke("rollback", "--yes")

    assert result.exit_code == 3
    assert "ROLLBACK INCOMPLETE" in result.output


def test_rollback_in_a_tty_asks_first(machine: fm.Machine) -> None:
    m = _full(machine)
    assert _invoke("--yes").exit_code == 0
    m.memory_version, m.tty, m.confirm_answer = "6.19.0", True, False

    result = _invoke("rollback")

    assert result.exit_code == 0
    assert m.prompts == ["Roll back to the state before the last update?"]
    assert "aborted — nothing was changed" in result.output
    assert m.pins == ["6.19.0"]


def test_options_placed_before_a_subcommand_are_noted_and_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(orch, "rollback", lambda **kwargs: calls.append(kwargs) or 0)

    result = _invoke("--yes", "--dry-run", "rollback")

    assert result.exit_code == 0
    assert "options placed before the subcommand are ignored" in result.stderr
    assert calls == [dict(yes=False, dry_run=False, verbose=False)]  # the flags did NOT travel


# ── the shipped timer unit ───────────────────────────────────────────────────


def test_the_shipped_timer_unit_runs_the_never_elevating_form() -> None:
    """The dependency the contract names: the installed units must keep
    working — their ExecStart is the ``--yes --scope=user`` form."""
    repo = Path(__file__).resolve().parent.parent
    service = (repo / "contrib" / "vesma-update.service").read_text()

    exec_start = next(line for line in service.splitlines() if line.startswith("ExecStart="))
    assert exec_start == "ExecStart=%h/.local/bin/vesma self-update --yes --scope=user"
    assert uc._DEFAULT_EXEC_START == "%h/.local/bin/vesma self-update --yes --scope=user"
    assert uc._FALLBACK_EXEC_START == "/usr/bin/env vesma self-update --yes --scope=user"


def test_bare_timer_without_a_verb_shows_help_and_exits_2() -> None:
    """The group's own convention is kept: no verb → help, exit 2."""
    result = _invoke("timer")

    assert result.exit_code == 2
    assert "Usage:" in result.output


def test_an_unknown_subcommand_is_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    orchestrator = _no_orchestrator(monkeypatch)

    result = _invoke("rollbackx")

    assert result.exit_code == 2
    assert orchestrator == []


# ── packaging: the wrapper scripts ship inside the wheel ─────────────────────


def test_every_hook_script_is_shipped_in_the_wheel_under_zcode_hooks() -> None:
    """The hooks leg refreshes the operator's wrapper from the package's own
    copy: ``contrib/zcode-hooks/*.py`` → ``vesma/_zcode_hooks/`` — every
    script, nothing else, one mapping per file (#481: never a directory)."""
    repo = Path(__file__).resolve().parent.parent
    pyproject = tomllib.loads((repo / "pyproject.toml").read_text())
    build = pyproject["tool"]["hatch"]["build"]["targets"]
    scripts = sorted(path.name for path in (repo / "contrib" / "zcode-hooks").glob("*.py"))

    assert len(scripts) >= 2, "the prod hook scripts must exist in contrib/zcode-hooks"
    mappings = {
        source: target
        for source, target in build["wheel"]["force-include"].items()
        if source.startswith("contrib/zcode-hooks/")
    }
    assert mappings == {
        f"contrib/zcode-hooks/{name}": f"vesma/_zcode_hooks/{name}" for name in scripts
    }
    assert orch._HOOKS_PACKAGE_DIR == "_zcode_hooks"
    # the sdist is gitignore-selected: a wheel built FROM it needs the sources
    assert not any(
        rule.rstrip("/") in {"contrib", "contrib/zcode-hooks"} for rule in build["sdist"]["exclude"]
    )
