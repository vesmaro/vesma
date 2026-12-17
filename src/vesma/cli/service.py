"""``vesma service`` CLI — install/uninstall (W4) + supervisor control plane (W3).

Two command groups share this sub-app:

* ``install`` / ``uninstall`` — the install flow (pack manifests, data
  dirs, venvs, the generated systemd user unit; wave W4).
* ``status`` / ``health`` / ``start`` / ``stop`` / ``restart`` / ``logs``
  — the thin client over the control socket (control-socket v1 §4.8),
  plus ``run`` — the supervisor entrypoint that owns the socket and the
  component tree in one process (wave W3).

CLI topology (variant B, owner-ratified 2026-10-23): the SYSTEM profile
moved to the ``vesma system`` domain (:mod:`vesma.cli.system_cmd`). The
former ``--system`` flag forms here stay as hidden deprecated aliases —
identical behavior + a one-line stderr hint (removal not before 9.0);
``update`` without ``--system`` refuses, pointing at the canonical
spelling.

MERGE NOTE (W3/W4 collision): both waves created this file; the resolved
shape is the concatenation of the two groups — one command function per
verb, no shared mutable state.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess  # nosec B404 - subprocess needed for systemctl with fixed argv
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn, TypeVar

import typer
import yaml
from rich.console import Console
from rich.table import Table
from rich.text import Text

from vesma.service import layout
from vesma.service.client import (
    ControlClient,
    ControlClientError,
    PreflightError,
    ProtocolError,
    ResponseTimeoutError,
    SocketUnavailableError,
    control_socket_path,
)
from vesma.service.control import MAX_TAIL
from vesma.service.errors import ManifestError
from vesma.service.home_lock import WriterLockBusyError, writer_lock
from vesma.service.install import InstallError, UninstallResult, install, uninstall
from vesma.service.instance_registry import (
    InstanceClaim,
    forget_profile_instance,
    record_user_profile_instance,
)
from vesma.service.system_install import (
    SystemInstallError,
    SystemUninstallResult,
    install_system,
    uninstall_system,
)
from vesma.service.system_update import SystemUpdateResult, update_system

service_app = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    name="service",
    help=(
        "Install/uninstall the vesma service (USER profile) and drive the "
        "supervisor control plane: status, start/stop/restart, logs, run.\n\n"
        "The client verbs (status/health/start/stop/restart/logs) talk to the "
        "running supervisor over its control socket; `install` sets up the "
        "systemd user unit and per-component venvs, and `run` starts the "
        "supervisor itself in the foreground. Every client verb accepts "
        "`--socket` to point at a non-default control socket (tests, "
        "multi-instance machines). The component registry verbs "
        "(install/update/configs/status of component MANIFESTS) live on "
        "`vesma service components`; `start/stop/restart` take one NAME or "
        "`--all` (topological order — wave B of CLI topology v2).\n\n"
        "The SYSTEM profile (FHS, root) is the `vesma system` domain: "
        "`vesma system install` / `uninstall` / `update`. The former "
        "`--system` flag forms here remain as hidden deprecated aliases."
    ),
    no_args_is_help=True,
)

console = Console()
logger = logging.getLogger("vesma.cli.service")

#: The log source named by the explicit empty-output message (the P2
#: cli-audit 2026-10-08 finding: `service logs` printed NOTHING on an
#: empty tail — silence is never an answer). Wave B of CLI topology v2
#: carried it from the former top-level `vesma logs` verb into `service
#: logs` (its canonical home since the wave).
LOG_SOURCE_NOTE = (
    "source: supervisor ring buffer via the control socket — lines emitted "
    "since the supervisor started; the component may not have run yet"
)

F = TypeVar("F", bound=Callable[..., Any])


# ── install/uninstall (wave W4) ───────────────────────────────────────


def _fail_install(exc: Exception) -> NoReturn:
    # Text(exc): report DATA must never pass through rich markup — an
    # exception message containing '[' is operator text, not formatting.
    console.print("[red]✗[/red]", Text(str(exc)))
    raise typer.Exit(1) from exc


def _deprecated_flag_hint(old_form: str, new_form: str) -> None:
    """One-line deprecation hint for a hidden legacy flag form (stderr).

    Standing design rule: flags do not replace subcommands. The
    ``--system`` flag forms moved to the ``vesma system`` domain (variant
    B, owner-ratified 2026-10-23); they keep working here — identical
    behavior, scripts must not be able to tell the difference — but point
    at the canonical spelling. stderr only — stdout stays clean for pipes
    and JSON consumers. Removal not before 9.0 (MAJOR).
    """
    typer.echo(f"[deprecated] `{old_form}` is deprecated — use: {new_form}", err=True)


@service_app.command(name="install")
def service_install(
    system: Annotated[
        bool,
        typer.Option(
            "--system",
            help="Deprecated flag form — use: `vesma system install`.",
            hidden=True,
        ),
    ] = False,
) -> None:
    """Install the service (the USER profile): pack manifests, dirs, venvs, unit.

    Idempotent — re-running regenerates every artifact (hand edits to the
    unit are overwritten by design, threat model "ручная правка юнита").
    Inside a container the filesystem hardening directives are loudly
    downgraded (marker in the unit + report lines).

    The SYSTEM profile has its own domain: `vesma system install` (FHS:
    /etc/vesma, /var/lib/vesma, /usr/local/lib/vesma; requires root). The former
    `--system` flag form remains here as a hidden deprecated alias —
    identical behavior, removal not before 9.0.
    """
    if system:
        _deprecated_flag_hint("vesma service install --system", "vesma system install")
    try:
        result = install_system() if system else install()
    except (InstallError, ManifestError, SystemInstallError) as exc:
        _fail_install(exc)
    for line in result.lines:
        downgraded_line = line.startswith("CONTAINER DOWNGRADE")
        warn_line = line.startswith(("WARN:", "note:", "preserved"))
        style = "[yellow]⚠[/yellow]" if (downgraded_line or warn_line) else "[green]✓[/green]"
        # Text(line): report lines carry operator data (paths, names) —
        # rendered without markup, only the prefix is styling.
        console.print(style, Text(line))
    console.print(f"[green]Service installed ({result.unit_path}).[/green]")
    # ADR-0049 wave 0: the registry is ADVISORY — a write problem is a
    # reported line, never an install failure. ADR-0058 Now-P0c: the row
    # carries the stamped port inventory (claim-vs-claim port conflicts).
    problem = record_user_profile_instance(result.unit_path.name, ports=result.ports)
    if problem is not None:
        console.print("[yellow]⚠[/yellow]", Text(problem))


@service_app.command(name="uninstall")
def service_uninstall(
    name: Annotated[
        str | None,
        typer.Argument(help="Component name (e.g. board, metrics).", show_default=False),
    ] = None,
    remove_all: Annotated[
        bool,
        typer.Option(
            "--all",
            help="Uninstall everything: stop/disable + remove the unit and all components.",
        ),
    ] = False,
    system: Annotated[
        bool,
        typer.Option(
            "--system",
            help="Deprecated flag form — use: `vesma system uninstall`.",
            hidden=True,
        ),
    ] = False,
) -> None:
    """Uninstall one component, or the whole USER installation with --all.

    Only files the install flow owns are removed (manifest, env file,
    venv). Component data dirs are operator data and are preserved.

    The SYSTEM profile has its own domain: `vesma system uninstall` (the
    exact inverse of the install-state; requires root). The former
    `--system` flag form remains here as a hidden deprecated alias —
    identical behavior, removal not before 9.0.
    """
    if system:
        _deprecated_flag_hint("vesma service uninstall --system", "vesma system uninstall")
    try:
        result: UninstallResult | SystemUninstallResult
        if system:
            if name is not None or remove_all:
                raise SystemInstallError(
                    "--system uninstalls the whole system profile — do not "
                    "combine it with a component name or --all"
                )
            result = uninstall_system()
        else:
            result = uninstall(name, remove_all=remove_all)
    except (InstallError, ManifestError, SystemInstallError) as exc:
        _fail_install(exc)
    for line in result.lines:
        warn_line = line.startswith(("WARN:", "preserved"))
        style = "[yellow]⚠[/yellow]" if warn_line else "[green]✓[/green]"
        console.print(style, Text(line))
    console.print("[green]Uninstall complete.[/green]")
    # ADR-0049 wave 0: a WHOLE-profile uninstall drops the instance's
    # registry row (a component uninstall keeps it). Advisory — a problem
    # is a reported line, never an uninstall failure.
    if not system and remove_all:
        problem = forget_profile_instance(profile="user")
        if problem is not None:
            console.print("[yellow]⚠[/yellow]", Text(problem))


@service_app.command(name="update")
def service_update(
    system: Annotated[
        bool,
        typer.Option(
            "--system",
            help="Deprecated flag form — use: `vesma system update`.",
            hidden=True,
        ),
    ] = False,
) -> None:
    """Deprecated alias surface: the SYSTEM profile lives on `vesma system update`.

    The user profile updates through `vesma self-update` (the pip channel
    owns user installs); the SYSTEM profile updates through
    `vesma system update` (specs/layout/v2 §3.13 — drift refuses loudly
    BEFORE any action, a failed health gate rolls back to the previous
    revision, re-runs are idempotent). The former `--system` flag form
    remains here as a hidden deprecated alias — identical behavior,
    removal not before 9.0; the bare form refuses.
    """
    if not system:
        _fail_install(
            SystemInstallError(
                "`vesma service update` targets the SYSTEM profile only —"
                " use: `vesma system update`; the user profile updates via"
                " `vesma self-update`"
            )
        )
    _deprecated_flag_hint("vesma service update --system", "vesma system update")
    try:
        result: SystemUpdateResult = update_system()
    except (InstallError, ManifestError, SystemInstallError) as exc:
        _fail_install(exc)
    for line in result.lines:
        warn_line = line.startswith(("WARN:", "note:", "preserved", "rollback:", "conffile kept"))
        style = "[yellow]⚠[/yellow]" if warn_line else "[green]✓[/green]"
        # Text(line): report lines carry operator data (paths, names) —
        # rendered without markup, only the prefix is styling.
        console.print(style, Text(line))
    console.print(f"[green]System profile updated ({result.engine_venv}).[/green]")


# ── control plane: shared plumbing (wave W3) ──────────────────────────


def _fail(message: str) -> NoReturn:
    console.print(f"[red]error:[/red] {message}")
    raise typer.Exit(code=1) from None


def _open_client(socket: Path | None) -> ControlClient:
    """Connect a thin client (§4.1 pre-flight inside ``connect``)."""
    client = ControlClient(socket or control_socket_path()[0])
    client.connect()
    return client


def _with_client(socket: Path | None, action: Callable[[ControlClient], Any]) -> Any:
    """Run one CLI verb against a fresh client; map errors to exit 1."""
    try:
        client = _open_client(socket)
    except PreflightError as exc:
        console.print(
            f"[red]refusing to connect ([§4.1] pre-flight)[/red]: {exc.problem}: {exc.path}"
        )
        if exc.fix_command:
            console.print(f"fix manually, then retry:\n  [bold]{exc.fix_command}[/bold]")
        raise typer.Exit(code=1) from None
    except SocketUnavailableError as exc:
        _fail(f"{exc} — is the supervisor running? (start it with `vesma service run`)")
    except ControlClientError as exc:
        _fail(str(exc))
    try:
        return action(client)
    except ProtocolError as exc:
        hint = (
            "" if exc.code_range != "unknown" else f" (unrecognized code, range: {exc.code_range})"
        )
        _fail(f"supervisor rejected the request: {exc.message}{hint}")
    except ResponseTimeoutError as exc:
        _fail(
            f"{exc} — the operation may or may not have taken effect; retry idempotent verbs safely"
        )
    except ControlClientError as exc:
        _fail(str(exc))
    finally:
        client.close()


# ── verbs: client side (§4.8 mapping is 1:1) ──────────────────────────


@service_app.command("status")
def status(
    component: Annotated[str | None, typer.Argument(help="Optional single component.")] = None,
    socket: Annotated[
        Path | None, typer.Option("--socket", help="Control socket override (tests).")
    ] = None,
    all_: Annotated[
        bool,
        typer.Option(
            "--all",
            help=(
                "Machine-wide layered discovery (ADR-0058 §6): registry claims → "
                "systemd unit scan → hello-probe, with explicit discrepancies."
            ),
        ),
    ] = False,
    deep: Annotated[
        bool,
        typer.Option(
            "--deep",
            help=(
                "With --all: also probe the config-declared default ports (api, "
                "mesh.tcp, mcp.front) for live holders outside the registry."
            ),
        ),
    ] = False,
) -> None:
    """Show the component state tree (or one component), or — with --all —
    every vesma instance on the machine.

    Default form: the live state (running/stopped/failed plus PID and uptime
    where available) as JSON for every installed component, or only the one
    named as the argument. Requires the supervisor to be up (`vesma service
    run`); exits 1 with a hint when the control socket does not answer.

    `--all` needs no supervisor: it merges the instance registries, scans
    `vesma*` systemd units (user and system; an unavailable systemctl is an
    honest `n/a`, not a failure) and hello-probes each claimed endpoint
    (loopback, ≤3 s), printing layer discrepancies explicitly. Port-scan
    beyond the claimed/config-declared ports is NOT done — that is `--deep`'s
    job. The output carries no secrets (ids, ports, paths, unit names only).
    """
    if all_:
        if component is not None:
            _fail(
                "--all discovers every instance machine-wide; a component name is a "
                "control-socket question — pass either --all or a component, not both"
            )
        if socket is not None:
            _fail("--all does not use the control socket — pass either --all or --socket")
        _status_all(deep=deep)
        return
    result = _with_client(socket, lambda client: client.status(component))
    console.print_json(json.dumps(result))


# ── status --all: machine-wide layered discovery (ADR-0058 §6) ─────────


def _scan_units() -> tuple[list[tuple[str, str]], str | None]:
    """Layer 2 — the systemd unit scan: every ``vesma*`` unit file, user
    AND system scope. Honest ``n/a``: a missing systemctl, a failing
    scope or a timeout yields a problem line, never a crash. Returns
    deduplicated ``(unit name, state)`` pairs."""
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return [], "unit scan: n/a (systemctl not found — no systemd on this machine)"
    units: list[tuple[str, str]] = []
    problems: list[str] = []
    for scope_flag, scope_name in (("--user", "user"), ("--system", "system")):
        try:
            result = subprocess.run(  # nosec B603 - fixed argv, no shell
                [systemctl, scope_flag, "list-unit-files", "vesma*", "--no-legend", "--plain"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f"unit scan ({scope_name}): n/a ({type(exc).__name__})")
            continue
        if result.returncode != 0:
            # A silent systemctl failure (no stderr, no stdout — e.g. a
            # container without a running systemd) still names its exit
            # code; a diagnosis line must never end in a bare colon.
            detail = (
                result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
            )[:200]
            problems.append(f"unit scan ({scope_name}): n/a (systemctl failed: {detail})")
            continue
        for line in result.stdout.splitlines():
            parts = line.split()
            if not parts or not parts[0].startswith("vesma"):
                continue
            units.append((parts[0], parts[1] if len(parts) > 1 else "?"))
    deduped: list[tuple[str, str]] = []
    for pair in units:
        if pair not in deduped:
            deduped.append(pair)
    return deduped, ("; ".join(problems) if problems else None)


def _deep_sweep_lines(claims: tuple[InstanceClaim, ...]) -> list[str]:
    """``--deep`` layer: probe the config-declared external ports (api,
    mesh.tcp, mcp.front) that NO LIVE claim covers; anything answering
    there is an uncoordinated holder — the exact incident class of
    2026-12-17. An unreadable config degrades to an ``n/a`` line.

    Fix wave (ADR-0058 §6): pass the LIVE claims only — a STALE claim
    (the judge's own verdict: nothing answers on its ports) covers
    nothing, so its ports MUST be swept; excluding them left the exact
    blind spot the sweep exists to close (a holder that took over a
    stale claim's port was invisible). Callers holding the merged view
    filter with ``state.claims`` before calling.

    Fix round 2 (cascade quality F-1): the ports resolve through
    :func:`vesma.config.load_settings` — the config FILE participates
    (the same loader the installer judges with) — never through a bare
    ``Settings()`` (env + defaults only). An operator running a
    non-default port in config.yaml was invisible to ``--deep``: exactly
    the uncoordinated-holder class the sweep exists to catch."""
    from pydantic import ValidationError

    from vesma.config import LegacyConfigError, LegacyStoreForkRefused, load_settings

    try:
        settings = load_settings()
        candidates = sorted(
            {
                int(settings.api.port),
                int(settings.mesh.tcp.port),
                int(settings.mcp.front.port),
            }
        )
    except (
        ValidationError,
        ValueError,
        OSError,
        yaml.YAMLError,
        LegacyConfigError,
        LegacyStoreForkRefused,
    ) as exc:
        # An unreadable config degrades to the honest n/a line (never a
        # crash): ValidationError/ValueError/OSError cover malformed
        # values and files, yaml.YAMLError covers a malformed YAML TEXT
        # (cascade round 3, Quality QF-1 — a hand-edited config.yaml must
        # not crash a diagnostic command); the two typed legacy guards
        # fire on legacy-era configs — a diagnostic must not turn them
        # into an exit-1 traceback panel.
        return [f"deep sweep: n/a (config unreadable: {type(exc).__name__})"]
    claimed = {p for row in claims for p in row.ports}
    from vesma.service import instance as instance_mod
    from vesma.service import instance_registry as registry

    lines: list[str] = []
    for port in candidates:
        if port <= 0 or port in claimed:
            continue
        # Module-qualified calls: tests patch the registry module's probe
        # seams, and these must route through it (no stale import bindings).
        if not registry.port_listening(registry.PROBE_HOST, port):
            continue
        holder = instance_mod.identify_http_holder(registry.PROBE_HOST, port)
        who = f"answers as {holder}" if holder else "does not identify itself"
        lines.append(f"live endpoint outside the registry: port {port} {who}")
    return lines


def _status_all(*, deep: bool) -> None:
    """Layered machine-wide discovery (ADR-0058 §6): the registry claims
    set the ORDER of display, the unit scan reconciles with systemd, the
    hello-probe verifies liveness and identity. Discrepancies print
    explicitly; the output carries no secrets (ids, ports, paths, unit
    names only). Diagnostic command — findings keep exit code 0; the
    loud-refusal class lives in the install/serve paths."""
    from vesma.service import instance_registry as registry

    # Module-qualified calls (test seams): status --all is READ-ONLY —
    # the judge's stale-mark sanitization belongs to find_conflicts, not
    # to a diagnostic.
    state = registry.load_claims()
    for problem in state.problems:
        console.print("[yellow]![/yellow]", Text(problem))
    claims = (*state.claims, *state.stale_claims)
    # The shared probe budget (ADR-0058 §6, fix wave): every connect +
    # identity probe spends one unit; exhausted evidence is reported
    # honestly, never rendered as silence.
    budget = registry.ProbeBudget(max_probes=registry.DEFAULT_PROBE_BUDGET)
    probes = {row: registry.probe_claim(row, budget=budget) for row in claims}
    stale_keys = {(row.scope, row.home) for row in state.stale_claims}

    table = Table(title="vesma instances (service status --all)")
    table.add_column("instance-id")
    table.add_column("scope")
    table.add_column("profile")
    table.add_column("ports")
    table.add_column("home")
    table.add_column("unit")
    table.add_column("liveness")
    for row, evidence in probes.items():
        holder = evidence.live_holder_id
        # Fix round 2 (cascade design finding): the verdict the judge has
        # ALREADY proven — a named holder (own or foreign) or an
        # unidentified listener — renders ALWAYS; a partial budget never
        # masks it. The unprobed remainder rides additively after the
        # verdict; a row with NO evidence at all stays honestly
        # "unprobed", never a false silence.
        if holder is not None and holder == row.instance_id:
            liveness = f"live ({holder})"
        elif holder is not None:
            liveness = f"FOREIGN holder ({holder})"
        elif evidence.listening_ports:
            held = ", ".join(str(p) for p in evidence.listening_ports)
            liveness = f"occupied, unidentified ({held})"
        elif evidence.unprobed_ports:
            unprobed = ", ".join(str(p) for p in evidence.unprobed_ports)
            liveness = f"unprobed (budget exhausted: {unprobed})"
        elif (row.scope, row.home) in stale_keys:
            liveness = "silent (stale claim)"
        else:
            liveness = "silent"
        if evidence.unprobed_ports and (holder is not None or evidence.listening_ports):
            # Cascade round 3 (QA): the additive tail must not repeat ports
            # already rendered by the verdict (ClaimProbe's documented
            # listening∩unprobed overlap — the renderer deduplicates).
            tail = [p for p in evidence.unprobed_ports if p not in evidence.listening_ports]
            if tail:
                liveness += "; unprobed (budget exhausted: " + ", ".join(str(p) for p in tail) + ")"
        table.add_row(
            Text(row.instance_id or "(unminted)"),
            Text(row.scope),
            Text(row.profile),
            Text(", ".join(str(p) for p in row.ports) or "-"),
            Text(row.home),
            Text(row.unit or "-"),
            Text(liveness),
        )
    console.print(table)
    if not claims:
        console.print(
            "registry: no instance claims recorded — nothing installed here, or "
            "the registries are unreadable (see the '!' lines above)"
        )

    units, unit_problem = _scan_units()
    if unit_problem is not None:
        console.print(Text(unit_problem))
    elif not units:
        console.print("unit scan: no vesma* units found")
    else:
        rendered = ", ".join(f"{name} ({state_})" for name, state_ in units)
        console.print(f"unit scan: {len(units)} vesma* unit(s): {rendered}")

    lines: list[str] = []
    claimed_units = {row.unit for row in claims if row.unit}
    for name, unit_state in units:
        if name not in claimed_units:
            lines.append(f"unit without a registry claim: {name} ({unit_state})")
    unprobed_total: set[int] = set()
    for row, evidence in probes.items():
        holder = evidence.live_holder_id
        has_verdict = holder is not None or bool(evidence.listening_ports)
        if evidence.unprobed_ports and not has_verdict:
            # Budget exhausted before ANY evidence: no silence verdict
            # exists — collect the honest "unprobed" line instead.
            unprobed_total.update(evidence.unprobed_ports)
            continue
        if holder is None and not evidence.listening_ports:
            ports = ", ".join(str(p) for p in row.ports) or "-"
            lines.append(
                f"registry claim without a live endpoint: {row.instance_id or '(unminted)'} "
                f"({row.home}, ports {ports})"
            )
        elif holder is not None and holder != row.instance_id:
            # A proven FOREIGN verdict is never dropped for a partial
            # budget (fix round 2): the row's unprobed remainder rides the
            # budget summary below, the verdict stays here.
            lines.append(
                f"endpoint holds a foreign instance-id: {row.home} claims "
                f"{row.instance_id or '(unminted)'} but the endpoint answers as "
                f"{holder}"
            )
        if evidence.unprobed_ports:
            # The unprobed remainder still reports honestly, verdict or not.
            unprobed_total.update(evidence.unprobed_ports)
    if unprobed_total:
        lines.append(
            f"probe budget exhausted, {len(unprobed_total)} endpoints unprobed: "
            + ", ".join(str(p) for p in sorted(unprobed_total))
        )
    if deep:
        # Fix wave: LIVE claims only — a stale claim covers nothing (the
        # judge's own verdict), its ports stay in the sweep.
        lines.extend(_deep_sweep_lines(state.claims))

    console.print()
    if lines:
        console.print("[bold]Discrepancies:[/bold]")
        for line in lines:
            console.print(Text(f"- {line}"))
    else:
        console.print("no discrepancies: registry, units and live endpoints agree")


@service_app.command("health")
def health(
    component: Annotated[str | None, typer.Argument(help="Optional single component.")] = None,
    socket: Annotated[
        Path | None, typer.Option("--socket", help="Control socket override (tests).")
    ] = None,
) -> None:
    """Show global and per-component health (or one component).

    Health is the supervisor's own verdict (healthz semantics): OK when the
    component process answers its readiness probe, DEGRADED/FAIL with the
    reason otherwise. Use it after `start`/`restart` to confirm the component
    actually came up, or pass a component name to check just that one.
    """
    result = _with_client(socket, lambda client: client.health(component))
    console.print_json(json.dumps(result))


@service_app.command("start")
def start(
    component: Annotated[
        str | None,
        typer.Argument(help="Component name from the manifest registry.", show_default=False),
    ] = None,
    all_components: Annotated[
        bool,
        typer.Option("--all", help="Start every installed component (dependency order)."),
    ] = False,
    socket: Annotated[
        Path | None, typer.Option("--socket", help="Control socket override (tests).")
    ] = None,
) -> None:
    """Start a component — or every installed one with --all (topo order).

    The single-component path is the same control-plane dispatch as
    always (idempotent: an already-running component is reported as-is,
    so start scripts can run this unconditionally) behind the wave-61
    target resolution: the NAME is checked against the registry first,
    bare invocation refuses (never a bulk mutation). `--all` starts in
    dependency order (`depends_on` before dependents) — lifted here from
    the former top-level `vesma start --all` (CLI topology v2 wave B).
    The hidden top-level `vesma start` alias calls the SAME function.
    Check `vesma service health` afterwards to confirm readiness.
    """
    from vesma.cli.components import start_command

    start_command(
        component,
        all_components=all_components,
        socket=socket,
        invoked_as="vesma service start",
        install_hint="vesma service components install --all",
        registry_hint="vesma service components status",
    )


@service_app.command("stop")
def stop(
    component: Annotated[
        str | None,
        typer.Argument(help="Component name from the manifest registry.", show_default=False),
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Skip the graceful phase (SIGKILL after a short delay).")
    ] = False,
    all_components: Annotated[
        bool,
        typer.Option("--all", help="Stop every installed component (reverse dependency order)."),
    ] = False,
    socket: Annotated[
        Path | None, typer.Option("--socket", help="Control socket override (tests).")
    ] = None,
) -> None:
    """Stop a component — or every installed one with --all (reverse topo).

    Graceful first (SIGTERM, short grace period); `--force` skips the
    graceful phase and SIGKILLs after a short delay — for a wedged
    process only, since in-flight work is lost. Idempotent per
    component: an already-stopped component is reported as-is. `--all`
    stops in REVERSE dependency order (dependents torn down before what
    they depend on) — lifted here from the former top-level `vesma stop
    --all` (CLI topology v2 wave B). The hidden top-level `vesma stop`
    alias calls the SAME function.
    """
    from vesma.cli.components import stop_command

    stop_command(
        component,
        all_components=all_components,
        socket=socket,
        force=force,
        invoked_as="vesma service stop",
        install_hint="vesma service components install --all",
        registry_hint="vesma service components status",
    )


@service_app.command("restart")
def restart(
    component: Annotated[
        str | None,
        typer.Argument(help="Component name from the manifest registry.", show_default=False),
    ] = None,
    all_components: Annotated[
        bool,
        typer.Option("--all", help="Restart every installed component (dependency order)."),
    ] = False,
    socket: Annotated[
        Path | None, typer.Option("--socket", help="Control socket override (tests).")
    ] = None,
) -> None:
    """Restart a component — or every installed one with --all (topo order).

    A restart is a real stop-then-start cycle, not a no-op replay: unlike
    start/stop it is NOT idempotent — a retry after a lost response
    performs a second restart. `--all` restarts in dependency order —
    lifted here from the former top-level `vesma restart --all` (CLI
    topology v2 wave B). The hidden top-level `vesma restart` alias
    calls the SAME function. Confirm readiness with `vesma service
    health`.
    """
    from vesma.cli.components import restart_command

    restart_command(
        component,
        all_components=all_components,
        socket=socket,
        invoked_as="vesma service restart",
        install_hint="vesma service components install --all",
        registry_hint="vesma service components status",
    )


@service_app.command("logs")
def logs(
    component: Annotated[
        str | None,
        typer.Argument(
            help=(
                "Component name from the manifest registry — reads the component's "
                "live ring buffer via the control socket. Omit to read the "
                "consolidated sources (--source core|journal|hooks|all) instead."
            )
        ),
    ] = None,
    follow: Annotated[
        bool, typer.Option("--follow", "-f", help="Stream new lines until the source stops.")
    ] = False,
    tail: Annotated[
        int,
        typer.Option("--tail", "-n", min=1, max=MAX_TAIL, help=f"Last N lines (<= {MAX_TAIL})."),
    ] = 100,
    socket: Annotated[
        Path | None, typer.Option("--socket", help="Control socket override (tests).")
    ] = None,
    source: Annotated[
        str,
        typer.Option(
            "--source",
            help=(
                "Consolidated source when NAME is omitted: core (the vesma.log "
                "file leg), journal (journald SYSLOG_IDENTIFIER=vesma*), hooks "
                "(tmpfs hook ledgers), or all (timestamp merge, default)."
            ),
        ),
    ] = "all",
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            help="Only lines with a parseable timestamp at/after this ISO date.",
        ),
    ] = None,
) -> None:
    """Show component logs (NAME) or the consolidated sources (--source).

    With a component NAME this reads the component's live ring buffer via
    the control socket — the topology-v2 surface, unchanged. Without a
    NAME, `--source` selects the consolidated operator view (ADR-0054
    node 1): the core file leg, journald (SYSLOG_IDENTIFIER=vesma*), the
    hooks tmpfs ledgers, or the timestamp-merged all. Every printed line
    passes the masking choke (historic unmasked content must not leak
    through the viewer), lines render as OPERATOR DATA through Text() —
    never rich markup — and an EMPTY result names the sources checked:
    silence is never an answer.
    """
    if component is not None:
        if source != "all":
            typer.echo(
                "[hint] --source is ignored with a component NAME (ring buffer "
                "is the component's source) — omit NAME or drop --source",
                err=True,
            )
        if follow:
            _with_client(
                socket,
                lambda client: client.follow_logs(
                    component, lambda line: console.print(Text(line)), tail=tail
                ),
            )
            return
        lines = _with_client(socket, lambda client: client.logs(component, tail=tail))
        if not lines:
            console.print(
                f"no log lines available for {component} ({LOG_SOURCE_NOTE})", style="yellow"
            )
            return
        for line in lines:
            console.print(Text(line))
        return

    # ── Consolidated sources (no NAME) ────────────────────────────────────
    if source not in {"core", "journal", "hooks", "all"}:
        console.print(f"[red]error:[/red] unknown --source {source!r} (core|journal|hooks|all)")
        raise typer.Exit(code=2) from None
    from vesma.cli._manager import load_settings_or_exit

    settings = load_settings_or_exit(None)
    settings.resolve_paths()
    since_dt = _parse_since(since) if since else None
    if since is not None and since_dt is None:
        console.print(f"[red]Invalid --since date: {since}[/red]")
        raise typer.Exit(1) from None

    tagged = _read_source_lines(settings, source, tail=tail, since_dt=since_dt)
    if not tagged:
        console.print(
            "no log lines available "
            f"(checked: {_named_sources(settings, source)})",  # silence is never an answer
            style="yellow",
        )
        return
    for tag, line in tagged:
        console.print(Text(f"{tag} {line}"))


# ── consolidated source readers (ADR-0054 node 1) ──────────────────────


def _parse_since(raw: str) -> datetime | None:
    """Parse ``--since`` as an ISO date; ``None`` on garbage (caller says)."""
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _parse_line_ts(line: str) -> datetime | None:
    """Leading ISO-8601 timestamp of a log line, or ``None``.

    Lines carry one of two prefix shapes: the core file leg
    (``2026-12-11T10:13:53+0300 …``, LoggingConfig.date_format) and the
    journald short-iso output (``2026-12-11T10:13:53+03:00 …``). Anything
    else — unparsable at merge — sinks to the tail of the merged view.
    """
    head = line[:35].split(" ", 1)[0]
    if not head or not head[:1].isdigit():
        return None
    try:
        parsed = datetime.fromisoformat(head)
    except ValueError:
        return None
    if parsed.tzinfo is None:  # naive prefix — treat as local time
        return parsed.astimezone()
    return parsed


def _named_sources(settings: Any, source: str) -> str:
    """The checked-sources sentence for an empty result (never silence)."""
    parts: list[str] = []
    if source in {"core", "all"}:
        parts.append(f"core file {Path(settings.logging.log_file).expanduser()}")
    if source in {"journal", "all"}:
        parts.append("journald SYSLOG_IDENTIFIER=vesma*")
    if source in {"hooks", "all"}:
        ledgers = [str(Path(p).expanduser()) for p in settings.logging.hooks_ledgers]
        ledgers.append(str(_hooks_ledger_dir()))
        parts.append("hook ledgers: " + ", ".join(ledgers))
    return "; ".join(parts) or f"unknown source {source!r}"


def _hooks_ledger_dir() -> Path:
    """Default hooks-ledger directory (the contrib contract's tmpfs home)."""
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        return Path(xdg) / "vesma-turn-usage"
    # ADR-0054 hooks contract: /dev/shm is the DOCUMENTED fallback of the
    # hook ledgers (the contrib scripts resolve the same default) — the
    # viewer only READS the operator's own tmpfs files here, never creates
    # temp files; deliberate design, not shared-dir usage.
    return Path("/dev/shm") / "vesma-turn-usage"  # nosec B108


def _read_core_source(settings: Any, *, tail: int) -> list[tuple[str, str, datetime | None]]:
    """Read the core file leg: rotated files oldest-first, then the live file."""
    log_path = Path(settings.logging.log_file).expanduser()
    rotated: list[Path] = []
    try:
        for candidate in log_path.parent.glob(log_path.name + ".*"):
            suffix = candidate.name[len(log_path.name) + 1 :]
            if suffix.isdigit():
                rotated.append(candidate)
    except OSError:
        rotated = []
    rotated.sort(key=lambda p: int(p.name[len(log_path.name) + 1 :]), reverse=True)
    lines: list[str] = []
    for path in [*rotated, log_path]:
        try:
            lines.extend(path.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            continue
    return [("core", line, _parse_line_ts(line)) for line in lines[-tail:]]


def _read_journal_source(*, tail: int) -> list[tuple[str, str, datetime | None]]:
    """Read the journald leg via ``journalctl`` (short-iso output)."""
    import shutil
    import subprocess  # nosec B404 — read-only journalctl query, fixed argv, no shell

    if shutil.which("journalctl") is None:
        return []
    try:
        from vesma.cli.components import _manifest_stems

        stems = sorted(_manifest_stems())
    except Exception:
        stems = []
    identifiers = ["vesma", *(f"vesma-{stem}" for stem in stems)]
    args = [
        "journalctl",
        "--quiet",
        "--no-pager",
        "--output=short-iso",
        "-n",
        str(tail),
        *(f"SYSLOG_IDENTIFIER={identifier}" for identifier in identifiers),
    ]
    try:
        # Fixed argv: binary resolved via shutil.which, arguments are
        # constants plus manifest-stem identifiers — no shell, no
        # untrusted input reaches the command line.
        proc = subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)  # nosec B603
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return [
        ("journal", line, _parse_line_ts(line)) for line in proc.stdout.splitlines() if line.strip()
    ]


def _read_hooks_source(settings: Any, *, tail: int) -> list[tuple[str, str, datetime | None]]:
    """Read the hooks tmpfs ledgers (untrusted-append content — masked)."""
    dirs = [Path(p).expanduser() for p in settings.logging.hooks_ledgers]
    dirs.append(_hooks_ledger_dir())
    lines: list[str] = []
    seen: set[Path] = set()
    for directory in dirs:
        if directory in seen or not directory.is_dir():
            continue
        seen.add(directory)
        for ledger in sorted(directory.glob("*.json")):
            try:
                lines.extend(ledger.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                continue
    return [("hooks", line, _parse_line_ts(line)) for line in lines[-tail:]]


def _read_source_lines(
    settings: Any,
    source: str,
    *,
    tail: int,
    since_dt: datetime | None = None,
) -> list[tuple[str, str]]:
    """Read masked, source-tagged lines for one consolidated source.

    Every line passes the masking choke BEFORE it leaves the process —
    the viewer must not become the leak channel for historic unmasked
    content (ADR-0054 node 3, viewer choke). ``all`` merges by parsed
    timestamp (unparsable lines sink to the tail, no deduplication — the
    node-4 console mute keeps the sets disjoint).
    """
    from vesma.log_masking import mask_log_text

    if source == "all":
        items = [
            *_read_core_source(settings, tail=tail),
            *_read_journal_source(tail=tail),
            *_read_hooks_source(settings, tail=tail),
        ]
        items.sort(key=lambda item: (item[2].timestamp() if item[2] else float("inf"), item[0]))
        items = items[-tail:]
    elif source == "core":
        items = _read_core_source(settings, tail=tail)
    elif source == "journal":
        items = _read_journal_source(tail=tail)
    elif source == "hooks":
        items = _read_hooks_source(settings, tail=tail)
    else:
        raise ValueError(f"unknown --source {source!r} (core|journal|hooks|all)")
    if since_dt is not None:
        boundary = since_dt if since_dt.tzinfo else since_dt.astimezone()
        items = [item for item in items if item[2] and item[2] >= boundary]
    return [(tag, mask_log_text(line)) for tag, line, _ts in items]


# ── verb: run — the supervisor entrypoint (server side) ───────────────


def _load_manifests() -> dict[str, Any]:
    """Installation manifests; the bundled pack when nothing is installed."""
    from vesma.service import load_bundled_manifest, load_installation

    components_dir = layout.components_dir()
    if components_dir.is_dir():
        return dict(load_installation(components_dir))
    bundled = ("board", "metrics")
    # A silent bundle fallback here is a loss-class event (card 0f75698d):
    # board/metrics look alive while operator components (e.g. mesh) are
    # NOT loaded. Make the fallback loud — journald carries the warning.
    logger.warning(
        "operator manifests not found at %s — using bundle fallback (%s); "
        "operator-installed components are NOT loaded",
        components_dir,
        ", ".join(bundled),
    )
    return {name: load_bundled_manifest(name, set(bundled)) for name in bundled}


@service_app.command("run")
def run(
    socket: Annotated[
        Path | None, typer.Option("--socket", help="Control socket override (tests).")
    ] = None,
    config: Annotated[
        str | None,
        typer.Option("--config", "-c", help="Path to config.yaml (bind/port of the core API)."),
    ] = None,
) -> None:
    """Run the vesma service: supervisor + control socket + in-process core.

    The memory-server core (the same app ``vesma serve`` runs) is embedded
    IN THIS PROCESS as the supervisor's own heart (service-lifecycle v1
    §3.1): death of the core = death of the supervisor (fail-fast, exit 1,
    the systemd unit restarts — there is deliberately no core-restart
    mechanism). Board and children come from their manifests.

    Single-instance: when a live supervisor already answers on the socket,
    exits 0 with a message (control-socket v1 §4.2 step 2).
    """
    from vesma.cli._manager import load_settings_or_exit
    from vesma.logging_setup import setup_logging
    from vesma.service.backend import CoreStartupError, ServiceApp

    try:
        manifests = _load_manifests()
    except Exception as exc:
        _fail(f"cannot load the installation manifests: {exc}")
    if not manifests:
        _fail("no component manifests found — install components first (wave W4)")

    settings = load_settings_or_exit(config)
    setup_logging(settings, console_mode="auto")
    # ADR-0054 node 2: retention sweeps in the service cycle (start +
    # every 24h, daemon thread; the CLI never sweeps).
    from vesma.logging_setup import start_retention_loop

    start_retention_loop(settings)
    host, port = settings.api.host, settings.api.port
    if settings.runtime.uvicorn_workers != 1:
        # The in-process core is ONE process by contract (SL §3.1); the
        # multiprocess serve profile does not apply here — say so loudly.
        console.print(
            "[yellow]warning[/yellow] runtime.uvicorn_workers="
            f"{settings.runtime.uvicorn_workers} ignored by `service run`: "
            "the in-process core is always single-process (workers=1)"
        )

    # ADR-0049 wave 1 (Lock 3): the identity (env VESMA_INSTANCE_ID from
    # the vesma@<id>.service template unit wins; the default instance
    # mints uuid on first boot — stable across restarts) + the typed
    # port-conflict refusal (card ff6a9385) BEFORE any bind. The socket
    # namespace follows the REQUESTED id: the default instance keeps
    # today's canonical socket, a template instance binds
    # instances/<id>/control.sock.
    from vesma.service.instance import (
        InstanceError,
        ensure_instance_id,
        preflight_api_port,
        resolve_requested_instance_id,
    )

    requested = resolve_requested_instance_id()
    try:
        identity = ensure_instance_id(settings.vesma.data_dir, env_value=requested)
        preflight_api_port(host, port)
    except InstanceError as exc:
        _fail(str(exc))

    app = ServiceApp(
        manifests,
        socket_path=socket,
        core_bind=(host, port),
        log=logger,
        config=config,
        component_configs=dict(settings.components),
        instance_id=identity,
        socket_instance_id=requested,
    )
    try:
        outcome = app.bind()
    except Exception as exc:
        _fail(f"control socket bind failed: {exc}")
    if outcome.status == "already-running":
        console.print(f"vesma service is already running (socket: {outcome.path})")
        raise typer.Exit(code=0)
    # ADR-0049 Lock 1 (wave 0): the supervisor is THE writer of its store
    # home — the per-home exclusive flock is held for the whole process
    # lifetime, AFTER the endpoint guard (the same-endpoint case answers
    # «already running» above; a DIFFERENT-endpoint supervisor over the
    # SAME home refuses here with the holder's name).
    lock_endpoint = f"service control={outcome.path} core=http://{host}:{port} instance={identity}"
    try:
        with writer_lock(settings.vesma.data_dir, endpoint=lock_endpoint):
            try:
                app.start()
            except CoreStartupError as exc:
                _fail(str(exc))
            core_part = f", core: http://{host}:{port}"
            if app.core_port is not None:  # port 0 resolved to the ephemeral port
                core_part = f", core: http://{host}:{app.core_port}"
            console.print(
                f"vesma service running (socket: {outcome.path}, pid: {os.getpid()}{core_part})"
            )
            code = app.wait()
            console.print(f"vesma service stopped (exit code: {code})")
    except WriterLockBusyError as exc:
        _fail(str(exc))
    raise typer.Exit(code=code)


@service_app.command("injector-unit")
def injector_unit(
    token_file: Annotated[
        Path,
        typer.Option(
            help=(
                "Agent token file for this harness identity "
                "(0600; re-read by the proxy on EVERY request)."
            )
        ),
    ],
    secret_file: Annotated[
        Path,
        typer.Option(
            help=(
                "Listener secret file (0600) — the only credential "
                "the harness presents to the proxy."
            )
        ),
    ],
    port: Annotated[
        int,
        typer.Option(
            help=(
                "Listener port — ONE injector per harness identity "
                "(canon: 8789 = zcode, further harnesses 8793+; ADR-0052 addendum)."
            )
        ),
    ] = 8789,
    upstream_port: Annotated[
        int,
        typer.Option(help="The core's /mcp plane port (canon: 8787)."),
    ] = 8787,
    no_instance_pin: Annotated[
        bool,
        typer.Option(
            help=(
                "Generate an UN-pinned unit — the explicit operator opt-out "
                "(ADR-0058 §5). By default the command reads the store home's "
                "current instance id (public service API) and stamps it, so "
                "the injector refuses a foreign core at startup AND mid-flight."
            )
        ),
    ] = False,
) -> None:
    """Render the systemd --user unit for the MCP token injector (ADR-0052).

    Prints the generated unit to stdout (read-only — this command never
    installs anything). Install by writing the output to
    ``~/.config/systemd/user/vesma-mcp-injector.service`` and running
    ``systemctl --user daemon-reload && systemctl --user enable --now
    vesma-mcp-injector.service``. The rotation invariant (rotation period
    strictly below the token TTL — 2x/day cadence against 24h TTL) is a
    deployment property; see the ADR-0052 runbook section.

    The unit is born PINNED (ADR-0058 §5 fix wave, cascade P1): unless
    ``--no-instance-pin`` is passed, the store home's current instance id
    (``vesma.data_dir`` — the identity the core serves on this machine;
    read-only, never minted) is stamped into the unit argv — an id-less
    home refuses the generation loud. The opt-out must stay a deliberate
    flag, never an implicit default.
    """
    from vesma.cli._manager import load_settings_or_exit
    from vesma.service.install import engine_venv
    from vesma.service.instance import read_persisted_instance_id
    from vesma.service.unitgen import UnitGenerationError, generate_injector_unit

    try:
        expected_instance_id: str | None = None
        if not no_instance_pin:
            store_home = load_settings_or_exit().vesma.data_dir
            expected_instance_id = read_persisted_instance_id(store_home)
            if expected_instance_id is None:
                raise UnitGenerationError(
                    "cannot pin the injector: the store home "
                    f"{store_home} carries no instance id yet — start the "
                    "core once (it mints the identity on first boot) or pass "
                    "--no-instance-pin to generate an un-pinned unit "
                    "deliberately (ADR-0058 §5)"
                )
        console.print(
            generate_injector_unit(
                layout.home(),
                engine_venv(),
                token_file,
                secret_file,
                port=port,
                upstream_port=upstream_port,
                expected_instance_id=expected_instance_id,
            ),
            markup=False,
            highlight=False,
        )
    except Exception as exc:  # UnitGenerationError and layout refusals
        _fail(str(exc))


if __name__ == "__main__":  # pragma: no cover — manual invocation
    service_app()
