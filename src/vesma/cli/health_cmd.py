"""``vesma health`` CLI sub-app — systematic health-check probes (5a3651de).

One door over the :mod:`vesma.health` probe registry:

* ``vesma health`` (bare) and ``vesma health check`` — the same check
  pass: every registered probe reports OK/WARN/FAIL/SKIP with a
  latency and its key metric; a summary line closes the report.
  Exit codes (the doctor's mirror, narrowed): 0 = no FAIL (WARN/SKIP
  allowed), 1 = at least one FAIL, 2 = config/usage error.
* ``--json`` prints the pinned ``vesma.health.v1`` object INSTEAD of
  the text table (pure payload on stdout — notices go to stderr);
* ``--probe ID`` (repeatable) runs a subset — an unknown id is a usage
  error (exit 2), never a silently-dropped probe;
* ``--deep`` enables the heavier optional probe variants (off by
  default);
* ``--snapshot`` forces the one memory-card summary for this run (the
  config's ``health_check.snapshot_to_memory`` enables it per-run).

Naming note: :mod:`vesma.cli.doctor` already owns a private
``_run_health_checks`` — untouched; the module namespaces are separate
(``vesma.health`` vs the doctor's checks), and the two surfaces answer
different questions (doctor = installation state; health = functional
probe pass over the running product's surfaces).
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from vesma.config import Settings
from vesma.health import (
    render_json,
    render_text,
    report_exit_code,
    run_probes,
    validate_probe_ids,
    write_snapshot,
)

console = Console()

health_app = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    name="health",
    help=(
        "Run systematic functional health probes over vesma surfaces.\n\n"
        "One pass over the probe registry (memory roundtrip, CCR "
        "compress/retrieve, assemble/usage loop, code-graph status, "
        "recall recency, service transport, hooks wiring): every probe "
        "reports OK, WARN, FAIL or SKIP with a latency and a key metric. "
        "Exit 0 = no FAIL, 1 = at least one FAIL, 2 = config/usage "
        "error. Bare `vesma health` runs the same pass as "
        "`vesma health check`."
    ),
    invoke_without_command=True,
    no_args_is_help=False,
)

ConfigOption = typer.Option(None, "--config", "-c", help="Path to config.yaml")


def _load_settings_or_exit2(config: str | None) -> Settings:
    """Load settings; a config error is a clean exit 2 (usage contract).

    The health command's own exit-code contract maps config/usage
    errors to 2 — including the legacy-era guards, which the generic
    CLI loader renders as exit 1. One line on stderr, never a
    traceback panel.
    """
    from pydantic import ValidationError

    from vesma.config import LegacyConfigError, LegacyStoreForkRefused, load_settings

    try:
        return load_settings(config)
    except (LegacyConfigError, LegacyStoreForkRefused) as exc:
        print(f"vesma: {exc}", file=sys.stderr)
        raise typer.Exit(2) from exc
    except ValidationError as exc:
        print(
            f"vesma: invalid config — {exc.error_count()} error(s): "
            f"{exc.errors()[0].get('msg', exc)}",
            file=sys.stderr,
        )
        raise typer.Exit(2) from exc


def _run_check(
    *,
    json_output: bool,
    probe_ids: list[str] | None,
    deep: bool,
    store: bool,
    snapshot: bool,
    config: str | None,
) -> None:
    """Run the probe pass and render the report (the shared impl)."""
    settings = _load_settings_or_exit2(config)
    cfg = settings.health_check
    if not cfg.enabled:
        print(
            "vesma: health checks are disabled in this config "
            "(health_check.enabled=false) — nothing to run",
            file=sys.stderr,
        )
        raise typer.Exit(2)

    if probe_ids:
        try:
            validate_probe_ids(probe_ids)
        except ValueError as exc:
            print(f"vesma: {exc}", file=sys.stderr)
            raise typer.Exit(2) from None

    report = run_probes(settings, probe_ids=probe_ids, deep=deep)

    # ONE run identity per invocation: the history rows and the snapshot
    # card carry the SAME correlation id (a --store --snapshot run joins
    # by it). The pinned JSON v1 stays frozen — the id rides the card
    # text and the store rows only.
    from vesma.health.store import new_run_id

    run_id = new_run_id()

    # History accumulation (Leg B's store plane, wired at the CLI layer
    # so run_probes stays side-effect-free for library callers): one row
    # per probe into the SAME metrics sidecar. The config section is the
    # master gate; --no-store suppresses for this run only. Best-effort
    # by the sink's refuse-and-log discipline — a broken sidecar never
    # breaks the check itself. A disabled vitals plane means no sidecar
    # exists to write into (create_vitals_store answers None) — the run
    # is then simply not persisted, and the CLI says so honestly.
    history_run_id: str | None = None
    if store and cfg.store_history:
        try:
            from vesma.health.store import persist_health_report
            from vesma.metrics.boundary import create_vitals_store

            sidecar = create_vitals_store(settings)
            if sidecar is None:
                print(
                    "vesma: history plane unavailable (vitals disabled) — "
                    "this run is not recorded in the trends store",
                    file=sys.stderr,
                )
            else:
                history_run_id = persist_health_report(sidecar, report, run_id=run_id)
        except Exception:  # telemetry must never sink the report
            logging.getLogger(__name__).debug(
                "health history persist failed (non-fatal)", exc_info=True
            )
            print(
                "vesma: history persist failed (non-fatal) — this run is "
                "not recorded in the trends store",
                file=sys.stderr,
            )

    # The --snapshot leg (or the config's per-run default): ONE memory
    # card summarizing the run. Built through the CLI manager singleton
    # — the runner's own manager is already closed by now. A failed card
    # write must NOT replace the whole report with a traceback: one
    # stderr line, rendering continues, the exit code stays the
    # report's (a failed snapshot is not a probe FAIL).
    snapshot_requested = snapshot or cfg.snapshot_to_memory
    snapshot_id: str | None = None
    if snapshot_requested:
        from vesma.cli._manager import get_manager

        try:
            snapshot_id = write_snapshot(
                get_manager(config),
                report,
                project_tag=cfg.snapshot_project,
                run_id=run_id,
            )
        except Exception as exc:
            print(f"vesma: snapshot write failed: {exc}", file=sys.stderr)

    if not report.results:
        # Honesty over a green lie: an empty report is not "all passed".
        print(
            "vesma: no probes ran — check health_check.probes toggles / --probe selection",
            file=sys.stderr,
        )

    if json_output:
        # The JSON payload is the pinned scripted surface — pure on
        # stdout; notices ride stderr so the schema stays byte-exact
        # for consumers.
        if snapshot_id is not None:
            print(f"vesma: snapshot written: {snapshot_id}", file=sys.stderr)
        print(render_json(report))
    else:
        console.print(render_text(report))
        if history_run_id is not None:
            console.print(f"[dim]history persisted: {history_run_id}[/dim]")
        if snapshot_id is not None:
            console.print(f"[green]✓[/green] snapshot written: {snapshot_id}")
        code = report_exit_code(report)
        if code != 0:
            console.print("[red]✗ One or more probes failed — see above.[/red]")
        elif report.results and report.summary["skip"] == len(report.results):
            # Everything answered SKIP (e.g. every explicitly requested
            # probe is toggled off on this installation): the green
            # "All probes passed" would be the green lie again — say
            # what actually happened. Exit code stays 0 (no FAIL).
            console.print("no FAIL — all probes skipped (not run on this installation)")
        elif report.results:
            console.print("[green]All probes passed (warnings/skips allowed).[/green]")
    raise typer.Exit(report_exit_code(report))


# The bare callback and the `check` subcommand carry the SAME flag
# surface (one impl, two doors — the doctor/recall precedent).


@health_app.callback(invoke_without_command=True)
def health(
    ctx: typer.Context,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit the pinned vesma.health.v1 JSON object instead of "
            "the text table (pure payload on stdout; notices on stderr).",
        ),
    ] = False,
    probe: Annotated[
        list[str] | None,
        typer.Option(
            "--probe",
            help="Run only these registry probes (repeatable, registry "
            "order preserved). Unknown ids exit 2.",
        ),
    ] = None,
    deep: Annotated[
        bool,
        typer.Option(
            "--deep",
            help="Enable the heavier optional probe variants (larger "
            "synthetic payloads, wider search windows). Off by default.",
        ),
    ] = False,
    store: Annotated[
        bool,
        typer.Option(
            "--store/--no-store",
            help="Write this run into the metrics history store "
            "(the SAME metrics sidecar; master switch: "
            "health_check.store_history). --no-store skips the "
            "history write for this run only.",
        ),
    ] = True,
    snapshot: Annotated[
        bool,
        typer.Option(
            "--snapshot",
            help="Write ONE memory card summarizing this run into the "
            "store (forced for this run; config default: "
            "health_check.snapshot_to_memory).",
        ),
    ] = False,
    config: str = ConfigOption,
) -> None:
    """Run the functional health probes and report status.

    The default command (bare `vesma health` = `vesma health check`):
    every registered probe reports OK, WARN, FAIL or SKIP with a
    latency and its key metric, and a summary line closes the report.
    Probes are in-process over the manager/sdk; the only write the
    pass makes to memory is the store-roundtrip probe's own tagged
    row, deleted before the probe answers. Exit codes: 0 = no FAIL
    (WARN/SKIP allowed), 1 = at least one FAIL, 2 = config/usage
    error (unknown --probe id, disabled surface, invalid config).
    """
    if ctx.invoked_subcommand is not None:
        # The subcommand (check) runs its own logic; options placed
        # BEFORE the subcommand word would be silently dropped
        # otherwise (the doctor/recall precedent).
        if json_output or probe or deep or not store or snapshot or config is not None:
            typer.echo(
                "note: options placed before the subcommand are ignored — "
                "pass them after it (e.g. `vesma health check --json`)",
                err=True,
            )
        return
    _run_check(
        json_output=json_output,
        probe_ids=probe,
        deep=deep,
        store=store,
        snapshot=snapshot,
        config=config,
    )


@health_app.command(name="check")
def check(
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit the pinned vesma.health.v1 JSON object instead of "
            "the text table (pure payload on stdout; notices on stderr).",
        ),
    ] = False,
    probe: Annotated[
        list[str] | None,
        typer.Option(
            "--probe",
            help="Run only these registry probes (repeatable, registry "
            "order preserved). Unknown ids exit 2.",
        ),
    ] = None,
    deep: Annotated[
        bool,
        typer.Option(
            "--deep",
            help="Enable the heavier optional probe variants (larger "
            "synthetic payloads, wider search windows). Off by default.",
        ),
    ] = False,
    store: Annotated[
        bool,
        typer.Option(
            "--store/--no-store",
            help="Write this run into the metrics history store "
            "(the SAME metrics sidecar; master switch: "
            "health_check.store_history). --no-store skips the "
            "history write for this run only.",
        ),
    ] = True,
    snapshot: Annotated[
        bool,
        typer.Option(
            "--snapshot",
            help="Write ONE memory card summarizing this run into the "
            "store (forced for this run; config default: "
            "health_check.snapshot_to_memory).",
        ),
    ] = False,
    config: str = ConfigOption,
) -> None:
    """Run the functional health probes and report status.

    One pass over the probe registry (memory roundtrip, CCR
    compress/retrieve, assemble/usage loop, code-graph status, recall
    recency, service transport, hooks wiring): every probe reports
    OK, WARN, FAIL or SKIP with a latency and its key metric. A
    surface that is not configured in this installation SKIPs (never
    FAILs); FAIL means configured but broken. Exit codes: 0 = no
    FAIL (WARN/SKIP allowed), 1 = at least one FAIL, 2 = config/
    usage error. With `--json`, the pinned vesma.health.v1 object
    replaces the text table entirely.
    """
    _run_check(
        json_output=json_output,
        probe_ids=probe,
        deep=deep,
        store=store,
        snapshot=snapshot,
        config=config,
    )


@health_app.command(name="trends")
def trends(
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            help="Write the self-contained offline HTML trend report to "
            "this path (inline CSS/SVG, renders with zero network). "
            "Without the flag a text table goes to stdout.",
        ),
    ] = None,
    last: Annotated[
        int,
        typer.Option(
            "--last",
            help="How many recent probe rows to render (newest first; "
            "clamped to the store's 1..1000 window).",
        ),
    ] = 100,
    config: str = ConfigOption,
) -> None:
    """Render trends over the accumulated health-check history.

    Reads the SAME metrics sidecar the check pass writes into (the
    ``health_check_runs`` rows) and renders per-probe latency
    sparklines, the status strip (ok/warn/fail/skip per run) and the
    data table. Reading history never runs probes and is not gated by
    ``health_check.enabled`` — it answers "how has the product's
    health trended" from what was already measured. Empty or absent
    history is reported honestly (exit 0, nothing to render). Exit
    codes: 0 = history rendered or honestly empty, 2 = config/usage
    error.
    """
    settings = _load_settings_or_exit2(config)

    from vesma.health.store import load_history
    from vesma.health.trends import render_trends_html, render_trends_text
    from vesma.metrics.boundary import create_vitals_store

    sidecar = create_vitals_store(settings)
    if sidecar is None:
        print(
            "vesma: history plane unavailable (vitals disabled) — no runs are being recorded",
            file=sys.stderr,
        )
        raise typer.Exit(0)
    rows = load_history(sidecar, limit=last)
    if not rows:
        print(
            "vesma: no health runs recorded yet — run `vesma health check` first",
            file=sys.stderr,
        )
        raise typer.Exit(0)
    if out is not None:
        path = render_trends_html(rows, out_path=out)
        print(f"trends report written: {path}")
    else:
        console.print(render_trends_text(rows))
