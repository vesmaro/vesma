"""``vesma integration *`` CLI subcommands — integration layer management.

Subcommand tree::

    vesma integration detect    — print detected harnesses + deploy paths
    vesma integration setup     — deploy to ALL detected harnesses + wire all agents
    vesma integration update    — bring stale files to current version
    vesma integration verify    — compare deployed files against shipped pack
    vesma integration uninstall — remove only stamped files

The plain ``setup`` command is the full host deployment (owner ruling,
board card ``vesma-integration-setup-default-all``): every detected target
gets the pack and every agent gets wired, non-interactively. Flags narrow.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markup import escape as markup_escape
from rich.table import Table

from vesma import __version__
from vesma.cli.agent_wiring import (
    DEFAULT_AGENTS_DIR,
    AgentInfo,
    WireResult,
    WireStatus,
    detect_agents,
    verify_agents,
    wire_agent,
)
from vesma.cli.integration import (
    CARRIER_DETECTORS,
    DeployResult,
    DeployStatus,
    IntegrationManager,
    PlaneState,
    VerifyResult,
    agents_surface_report,
    carrier_report_version,
    carrier_shadow_signal,
    discover_carriers,
    face_shadow_candidates,
    freshness_against,
    known_homes,
    load_targets,
    registry_claims,
    surface_collisions,
)

console = Console()


# ── snapshot pretty-printer (cli-audit 2026-10-08 P2) ─────────────────────────


def format_snapshot_scalar(value: Any) -> str:
    """Human form of one snapshot scalar: lists comma-joined, rest as str()."""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value) if value else "(none)"
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in value.items()) if value else "(empty)"
    return str(value)


def print_snapshot_entry(console_: Console, key: str, value: Any, *, indent: str = "  ") -> None:
    """One stats/snapshot entry, human-readable.

    cli-audit 2026-10-08 (P2 ``stats``/``filter``/``export --dry-run``):
    raw Python dict reprs (with embedded newlines mid-value) used to leak
    into the terminal. Scalars print inline as ``key: value``; a dict prints
    as a header line plus ``subkey: value`` sub-lines (nested dicts flatten
    to ``k=v`` pairs); lists comma-join. Scripted consumers use --json.
    """
    if isinstance(value, dict):
        if not value:
            console_.print(f"{indent}[bold]{key}[/bold]: (empty)")
            return
        console_.print(f"{indent}[bold]{key}[/bold]:")
        for sub_key, sub_value in value.items():
            console_.print(f"{indent}  [bold]{sub_key}[/bold]: {format_snapshot_scalar(sub_value)}")
    else:
        console_.print(f"{indent}[bold]{key}[/bold]: {format_snapshot_scalar(value)}")


integration_app = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    name="integration",
    help=(
        "Manage Vesma integration layer (instructions, skills, prompts, MCP).\n\n"
        "Deploys and verifies the per-harness integration pack into detected "
        "agent tools (instructions, skills, prompts, MCP registration). "
        "`detect` prints what is installed; every deploy verb supports "
        "`--dry-run` and an alternate `--home` for cross-environment installs."
    ),
    no_args_is_help=True,
)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _manager(pack_root: Path | None = None, home: Path | None = None) -> IntegrationManager:
    """Build an IntegrationManager bound to the current package version."""
    return IntegrationManager(version=__version__, pack_root=pack_root, home=home)


HomeOption = typer.Option(
    "--home",
    help="Deploy into an alternate home directory (cross-environment installs, "
    "e.g. another container's home or a dotfiles checkout). ~ in targets.yaml "
    "resolves against it.",
)


def _resolve_targets(targets: list[str] | str | None, home: Path | None = None) -> list[str]:
    """Resolve ``--target`` value(s) to a concrete list of target names.

    ``None`` or ``"all"`` / ``["all"]`` → every detected target (the
    plain-command default). A plain string is accepted for the commands
    that still use a single ``--target``. Specific names are validated
    against the config; a name that is not detected warns and is skipped,
    an unknown name exits 1. Duplicates are collapsed, order preserved.
    """
    if isinstance(targets, str):
        targets = [targets]
    cfg = load_targets(home=home)

    def _detected_names() -> list[str]:
        detected = cfg.detected()
        if not detected:
            console.print("[yellow]No agent harnesses detected.[/yellow]")
            console.print(
                "  Looked for: " + ", ".join(str(p) for t in cfg.targets for p in t.detect_paths)
            )
            return []
        return [t.name for t in detected]

    if not targets or targets == ["all"]:
        return _detected_names()

    resolved: list[str] = []
    for target in targets:
        if target == "all":
            resolved.extend(_detected_names())
            continue
        tgt = cfg.get(target)
        if tgt is None:
            console.print(f"[red]Unknown target: {target}[/red]")
            console.print(f"  Available: {', '.join(t.name for t in cfg.targets)}")
            raise typer.Exit(1)

        if not tgt.is_detected():
            console.print(f"[yellow]Target {target!r} not detected (paths missing).[/yellow]")
            console.print("  Detect paths:")
            for p in tgt.detect_paths:
                console.print(f"    {p} {'✓' if p.exists() else '✗'}")
            continue

        if target not in resolved:
            resolved.append(target)

    return resolved


def _print_deploy_result(result: DeployResult, *, dry_run: bool) -> None:
    """Pretty-print a DeployResult."""
    prefix = "[dry-run] " if dry_run else ""
    table = Table(title=f"{prefix}Target: {result.target_name}", show_lines=False)
    table.add_column("Status", style="bold")
    table.add_column("File")
    table.add_column("Version")
    table.add_column("Note")

    for f in result.files:
        status_style = {
            DeployStatus.DEPLOYED: "green",
            DeployStatus.UPDATED: "yellow",
            DeployStatus.CURRENT: "dim",
            DeployStatus.SKIPPED: "dim",
        }.get(f.status, "white")
        table.add_row(
            f"[{status_style}]{f.status.value}[/{status_style}]",
            str(f.destination),
            f.deployed_version or "—",
            f.note,
        )
    console.print(table)

    if result.mcp_registered or result.mcp_note:
        icon = "[green]✓[/green]" if result.mcp_registered else "[yellow]⚠[/yellow]"
        console.print(f"  {icon} MCP: {result.mcp_note}")


def _print_verify_result(result: VerifyResult) -> None:
    """Pretty-print a VerifyResult."""
    table = Table(title=f"Verify: {result.target_name}")
    table.add_column("Status", style="bold")
    table.add_column("File")
    table.add_column("Deployed")
    table.add_column("Note")

    for f in result.files:
        status_style = {
            DeployStatus.CURRENT: "green",
            DeployStatus.STALE: "yellow",
            DeployStatus.MISSING: "red",
            DeployStatus.SKIPPED: "dim",
        }.get(f.status, "white")
        table.add_row(
            f"[{status_style}]{f.status.value}[/{status_style}]",
            str(f.destination),
            f.deployed_version or "—",
            f.note,
        )
    console.print(table)


# ── Agent wiring helpers ──────────────────────────────────────────────────────


def _print_agent_wiring_results(results: list[WireResult], *, dry_run: bool) -> None:
    """Pretty-print a batch of agent wiring results."""
    prefix = "[dry-run] " if dry_run else ""
    table = Table(title=f"{prefix}Agent MCP wiring", show_lines=False)
    table.add_column("Status", style="bold")
    table.add_column("Agent")
    table.add_column("Note")

    for r in results:
        status_style = {
            WireStatus.WIRED: "green",
            WireStatus.DRY_RUN: "cyan",
            WireStatus.ALREADY_WIRED: "dim",
            WireStatus.SKIPPED_TOOL_PROFILE: "dim",
            WireStatus.SKIPPED_NO_FRONTMATTER: "dim",
            WireStatus.ERROR: "red",
        }.get(r.status, "white")
        table.add_row(
            f"[{status_style}]{r.status.value}[/{status_style}]",
            r.name,
            r.note,
        )
    console.print(table)


def _resolve_agents_to_wire(
    agents: list[AgentInfo],
    *,
    select: str | None,
    wire_all: bool,
) -> list[AgentInfo]:
    """Filter the detected agents to the set the user wants to wire.

    Selection logic:

    * ``--all`` → every agent that is not already wired and does not use
      ``tool_profile``.
    * ``--select name1,name2`` → agents whose ``name`` or filename stem
      matches one of the comma-separated selectors. Already-wired and
      ``tool_profile`` agents are still skipped (with a note) to keep the
      operation safe and idempotent.
    """
    if select:
        wanted = {s.strip().lower() for s in select.split(",") if s.strip()}
        selected: list[AgentInfo] = []
        for agent in agents:
            stem = agent.path.stem.removesuffix(".agent")
            keys = {agent.name.lower(), stem.lower(), agent.filename.lower()}
            if keys & wanted:
                selected.append(agent)
        return selected

    if wire_all:
        return [agent for agent in agents if not agent.has_vesma and not agent.uses_tool_profile]

    # No selection — wire nothing (the caller handles the interactive prompt).
    return []


def _print_prune_report(home: Path, *, dry_run: bool, label: bool = False) -> int:
    """Run the whole-table duplicate prune for ONE home, print the report.

    Move-only, stamped-only, one timestamped backup root per run (the
    mover contract of :meth:`IntegrationManager
    .prune_flat_skill_surfaces`); returns the number relocated. Used by
    both the standalone ``integration prune`` verb and the
    ``setup --prune-duplicates`` alias.
    """
    mgr = _manager(home=home)
    prefix = "[cyan][dry-run][/cyan] " if dry_run else ""
    try:
        result = mgr.prune_flat_skill_surfaces(dry_run=dry_run)
    except Exception as exc:
        console.print(f"[red]✗ Prune failed: {exc}[/red]")
        raise typer.Exit(1) from exc
    if label:
        console.print(f"[bold]home {home}[/bold]")
    if not result.moved_total:
        console.print(
            f"{prefix}Nothing to prune — no stamped vesma-* duplicates in {home} flat surfaces."
        )
        return 0
    if result.backup_dir is None:  # moved_total > 0 ⇒ planned dir reported
        console.print(f"{prefix}[red]✗ Prune reported moves without a backup dir[/red]")
        raise typer.Exit(1)
    console.print(f"{prefix}Moving duplicates into backup: [bold]{result.backup_dir}[/bold]")
    for surface in result.surfaces:
        for src, dest in surface.moved:
            console.print(f"  {prefix}{src} [dim]→[/dim] {dest}")
    kept = sum(surface.kept for surface in result.surfaces)
    untouched = f", {kept} non-vesma/unstamped entries untouched" if kept else ""
    verb = "Would prune" if dry_run else "Pruned"
    console.print(f"[green]✓[/green] {verb} {result.moved_total} duplicate(s){untouched}.")
    return result.moved_total


def _run_skill_prune(*, home: Path | None, dry_run: bool) -> None:
    """Prune-only mode of ``integration setup --prune-duplicates`` (alias of
    the standalone ``integration prune`` verb): no deploy, no MCP
    registration, no agent wiring — the stamped ``vesma-*`` duplicates
    across the whole flat-skills table (registry targets + retired legacy
    surfaces, M-slice §3.D) relocate into one timestamped backup directory
    (or the honest no-op line when every surface is already clean).
    """
    _print_prune_report(home if home is not None else Path.home(), dry_run=dry_run)


def _run_agent_wiring(
    agents: list[AgentInfo],
    *,
    mode: str,
    dry_run: bool,
) -> list[WireResult]:
    """Wire a list of agents and print the results. Returns the results."""
    results = [wire_agent(agent.path, mode=mode, dry_run=dry_run) for agent in agents]
    _print_agent_wiring_results(results, dry_run=dry_run)
    return results


# ── Commands ──────────────────────────────────────────────────────────────────


def _print_carrier_faces(home: Path | None) -> None:
    """Machine-readable per-face carrier verdict (M-slice §3.C-3).

    What the coordinator used to do with manual ``ls`` sweeps becomes one
    stable line per face: ``carrier=yes`` names the path, the version and
    the MANIFEST POSITION (provenance); ``carrier=no`` is a clean miss;
    ``carrier=shadow`` lists the unrecognised vesma-like store directories
    that trigger the §3.C-1 bare-run refusal. Registry rows (advisory
    harness data) report present claims AND the honest
    «registry says installed, directory gone» stale-carrier line.
    Collision rows (owner word 2026-12-23, «частное над общим»): a name
    on BOTH a proven private carrier layer and a shared-generic flat
    surface is a defect state — the private layer wins, the generic copy
    is a prune candidate (never an update candidate — updating the generic
    layer deepens the masking). Rows carry ``kind=skills`` (the M-slice
    class) or ``kind=agents`` (the carrier-first agents class, HIM wave
    2026-12-24: stamped flat agent files beside a live carrier that
    bundles the agents payload).

    Cross-home visibility rides :func:`known_homes` (primary + container
    up-search + siblings + extras), so a probe from inside a box reports
    the whole machine honestly.
    """
    served = home if home is not None else Path.home()
    homes = known_homes(served)
    console.print("\n[bold]vesma plugin carriers[/bold] (read-only probe, machine-scoped)")
    # Review S-P3b: FS names/paths are DATA — the markup escape keeps them
    # intact no matter what bracket shapes an install directory carries;
    # the machine-readable key=value tokenization never depends on that.
    esc = markup_escape
    console.print(
        f"  home={esc(str(served))} homes-probed={len(homes)} — carrier rows cover every "
        "probed home; shadow/registry/collision rows: served home only"
    )
    sightings = discover_carriers(served)
    for face, _detector in CARRIER_DETECTORS:
        face_hits = [s for s in sightings if s.face == face]
        if face_hits:
            for s in face_hits:
                version = carrier_report_version(s) or "?"
                position = s.carrier.manifest_position or "unreadable"
                console.print(
                    f"  face={face} carrier=yes home={esc(str(s.home))} "
                    f"path={esc(str(s.carrier.root))} version={version} manifest={position}"
                )
            continue
        candidates = face_shadow_candidates(served, face)
        if candidates:
            listing = ", ".join(esc(str(candidate)) for candidate in candidates)
            console.print(f"  face={face} carrier=shadow candidates={listing}")
        else:
            console.print(f"  face={face} carrier=no")
    for claim in registry_claims(served):
        if claim.exists:
            console.print(
                f"  registry face={claim.face} version={claim.version or '?'} "
                f"path={esc(str(claim.install_path))} state=present"
            )
        else:
            console.print(
                f"  registry face={claim.face} version={claim.version or '?'} "
                f"path={esc(str(claim.install_path))} state=gone — registry says installed, "
                "directory gone (stale carrier; the redirect it implies is NOT cancelled)"
            )
    for collision in surface_collisions(served):
        # No brackets around the listing: rich would read ``[name]`` as a
        # markup tag and silently drop it from the report.
        names = ", ".join(esc(name) for name in collision.names[:5])
        more = f" (+{len(collision.names) - 5} more)" if len(collision.names) > 5 else ""
        console.print(
            f"  collision surface={esc(str(collision.surface))} kind={collision.kind} "
            f"face={collision.face} "
            f"carrier-home={esc(str(collision.carrier_home))} names={names}{more} — "
            "private wins; generic copy shadows/masks — prune candidate "
            f"(`vesma integration prune --home {esc(str(served))}`)"
        )
    # Plugin-agents surface probe (owner word 2026-12-24): the incident
    # class where a harness drops the plugin's MCP server and silently
    # loses the pack's plugin-carried subagents while skills stay visible.
    # Machine-readable rows keyed per face; the plane GET reproduces the
    # connector shim's probe logic (3s cap) — status code and latency
    # only, the house token never leaves memory.
    for report in agents_surface_report(served):
        profiles = "ok" if report.unresolvable == 0 else f"{report.unresolvable}-unresolvable"
        line = (
            f"  face={report.face} agents={report.state.value} "
            f"profiles={profiles} plane={report.plane.state.value}"
        )
        if report.plane.state in (PlaneState.ALIVE, PlaneState.UNREACHABLE):
            line += f" code={report.plane.code} latency={report.plane.latency_ms}ms"
        notes: list[str] = []
        if report.flat_stamped:
            names = ", ".join(esc(name) for name in report.flat_stamped[:5])
            more = (
                f" (+{len(report.flat_stamped) - 5} more)" if len(report.flat_stamped) > 5 else ""
            )
            notes.append(f"flat stamped: {names}{more}")
        for profile in report.profiles:
            for server in profile.missing_servers:
                notes.append(
                    f"{esc(profile.name)}: server '{esc(server)}' not in the plugin's mcp.json"
                )
            for tool in profile.bare_tools:
                notes.append(f"{esc(profile.name)}: bare tool form '{esc(tool)}'")
            if profile.parse_error:
                notes.append(f"{esc(profile.name)}: frontmatter unreadable")
        if notes:
            line += " — " + "; ".join(notes)
        if report.recipe:
            line += ("; " if notes else " — ") + report.recipe
        console.print(line)


@integration_app.command(name="detect")
def detect_cmd(
    home: Annotated[Path | None, HomeOption] = None,
) -> None:
    """Print detected agent harnesses and their deploy paths.

    Scans the machine for supported harnesses (editors, agent CLIs) and
    shows, per harness, which integration targets exist and where their
    files would deploy. Read-only — the pre-flight before an `install`
    or `update` run, and the way to check what a `--home` override sees.

    Since the M-slice the command also prints the machine carrier probe:
    per store face a ``carrier=yes(path,version,manifest-position)`` /
    ``no`` / ``shadow(candidate dirs)`` line, the advisory registry rows
    (including «registry says installed, directory gone»), and the
    private-vs-generic collision rows. That is the diagnostics surface
    the §3.C shadow refusal points at.

    Since the plugin-agents probe (owner word 2026-12-24) every face also
    gets a machine-readable ``face=<face> agents=<state> profiles=<verdict>
    plane=<verdict>`` row — the agents-surface state (bundled / fallback /
    missing / duplicate / absent), how many payload agent profiles resolve
    against the plugin's own mcp.json, and whether the injector plane
    answers (read-only GET, connector-shim logic, 3s cap).
    """
    cfg = load_targets(home=home)
    detected = cfg.detected()

    _print_carrier_faces(home)

    if not detected:
        console.print("[yellow]No agent harnesses detected.[/yellow]")
        console.print("\nSearched for:")
        for t in cfg.targets:
            for p in t.detect_paths:
                console.print(f"  {t.name}: {p}")
        return

    table = Table(title="Detected harnesses")
    table.add_column("Target", style="bold cyan")
    # cli-audit 2026-10-08 (P3): the path columns used to ellipsize to
    # "ubu…" on an 80-column terminal. Paths print ~-abbreviated (the
    # columns lose 30+ chars of $HOME noise) and fold (wrap) instead of
    # truncating — nothing is unreadable at any width.
    table.add_column("Detect path", overflow="fold")
    table.add_column("Deploy map", overflow="fold")

    def _short(p: Path | str) -> str:
        s = str(p)
        home = str(Path.home())
        return ("~" + s[len(home) :]) if s.startswith(home) else s

    for t in detected:
        detect_str = "\n".join(_short(p) for p in t.detect_paths)
        deploy_str = "\n".join(f"{k} → {_short(v)}" for k, v in t.deploy_map.items())
        table.add_row(t.name, detect_str, deploy_str)
    console.print(table)

    console.print(
        "\n[dim]Run [bold]vesma integration setup[/bold] to deploy the "
        "integration pack to every detected harness.[/dim]"
    )


def _report_carrier_redirects(results: list[DeployResult]) -> bool:
    """Print the A1 redirect-refresh report. True when any redirect exists.

    A1 redirect-refresh (6.23.4, Phase 1): a carrier-owned surface whose
    owning carrier needs a refresh is never silently skipped — the
    refresh belongs to the OWNING channel. This gate REPORTS the exact
    command per redirect row and the caller exits 3 (loud,
    non-auto-executing; auto-execution is a Phase 2 decision). Row
    freshness is per-row honest (review F1): a proven-stale carrier
    reads «older than this release», an unknown-freshness one
    (unreadable manifest or cross-scheme version line —
    ``freshness_against``) reads «freshness unknown» — the header stays
    neutral because the report never knows which rows it holds until it
    renders them.
    """
    redirects = [row for result in results for row in result.redirects]
    if not redirects:
        return False
    console.print(
        f"\n[red]⚠ {len(redirects)} carrier-owned surface(s) need a refresh through "
        "their owning channel (A1 redirect, NOT auto-executed):[/red]"
    )
    for row in redirects:
        version = row.carrier_version or "unknown"
        state = freshness_against(row.carrier_version, __version__)
        freshness = "older than this release" if state == "stale" else "freshness unknown"
        console.print(
            f"  • {row.target}/{row.kind} — carrier v{version} "
            f"({freshness}; face {row.face}) in {row.carrier_home}"
        )
        console.print(f"    [bold]refresh: {row.command}[/bold]")
    console.print(
        "[dim]  nothing was written beside a carrier; auto-execution is a Phase 2 decision.[/dim]"
    )
    return True


def _reject_carrier_shadow(home: Path | None) -> None:
    """§3.C-1 fail-close gate for BARE deploy verbs (no explicit --target).

    A home that shows carrier-like store evidence the detectors cannot
    prove, plus stamped flat copies already minted, is the trap that
    re-deployed the duplicate layer on 2026-12-23: deploying blind would
    mint it again beside the (undetected) live carrier. The run STOPS
    before any deploy row — redirect line + exit 3, the same loud-refusal
    class as A1. The escape is an explicit ``--target <name>`` (ops
    override); the diagnostics surface is ``vesma integration detect``.
    A clean CLI-only home (no store evidence, no shadow candidates) never
    reaches this refusal — :func:`carrier_shadow_signal` requires both
    conditions at once.
    """
    signal = carrier_shadow_signal(home)
    if signal is None:
        return
    console.print(
        "\n[red]⚠ carrier-shadow: no vesma plugin carrier was detected, but this home "
        "shows unrecognised carrier-like store layouts — refusing to deploy the flat "
        "layer blind:[/red]"
    )
    for candidate in signal.candidates:
        console.print(f"  • possible undetected carrier layout in {markup_escape(str(candidate))}")
    console.print(
        f"  • {len(signal.stamped_flat)} stamped flat vesma-* copies already present "
        "(evidence a carrier layer exists that the CLI is not seeing)"
    )
    console.print(
        "[dim]  nothing was deployed. Diagnostics: [bold]vesma integration detect "
        f"--home {signal.home}[/bold]; ops override: pass an explicit [bold]--target "
        "<name>[/bold] (per-surface, intentional).[/dim]"
    )
    raise typer.Exit(3)


@integration_app.command(name="setup")
def setup_cmd(
    target: Annotated[
        list[str] | None,
        typer.Option(
            "--target",
            "-t",
            help="Narrow to specific harness(es); repeatable, e.g. --target copilot "
            "--target zcode. Default: ALL detected harnesses ('all' accepted).",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show what would be deployed without writing"),
    ] = False,
    prune_duplicates: Annotated[
        bool,
        typer.Option(
            "--prune-duplicates",
            help="Prune-only repair run: move stamped vesma-* skill duplicates "
            "out of ~/.agents/skills/ into a timestamped backup directory "
            "(MOVE, never delete; a re-run with nothing to prune is a safe "
            "no-op). Skips deploy, MCP registration and agent wiring.",
        ),
    ] = False,
    no_mcp: Annotated[
        bool,
        typer.Option("--no-mcp", help="Skip MCP server registration"),
    ] = False,
    vesma_bin: Annotated[
        str | None,
        typer.Option("--vesma-bin", help="Path to the vesma executable for MCP registration"),
    ] = None,
    wire_agents: Annotated[
        bool,
        typer.Option(
            "--wire-agents",
            help="Accepted for backward compatibility — agent wiring is already "
            "the default (no-op).",
        ),
    ] = False,
    no_wire_agents: Annotated[
        bool,
        typer.Option(
            "--no-wire-agents",
            help="Skip agent MCP wiring entirely.",
        ),
    ] = False,
    all_agents: Annotated[
        bool,
        typer.Option(
            "--all",
            help="Accepted for backward compatibility — wiring already covers all "
            "unwired agents (no-op).",
        ),
    ] = False,
    select_agents: Annotated[
        str | None,
        typer.Option(
            "--select",
            help="Narrow agent wiring to these comma-separated agent names/stems.",
        ),
    ] = None,
    precise: Annotated[
        bool,
        typer.Option(
            "--precise",
            help="Use individual vesma/vesma_* tool names instead of vesma/* wildcard.",
        ),
    ] = False,
    home: Annotated[Path | None, HomeOption] = None,
) -> None:
    """Deploys to ALL detected harnesses on this host and wires all agents.

    Use flags to narrow. This is the single entry point: the plain command
    performs the full host deployment — file deployment, MCP registration,
    and agent MCP wiring — in ONE non-interactive pass. Idempotent:
    re-running refreshes stale files without duplicating.

    Narrowing / custom flags:

    * ``--target <name>`` (repeatable) — deploy only the named harness(es);
      ``all`` is accepted and means the default.
    * ``--no-wire-agents`` — skip agent MCP wiring.
    * ``--wire-agents`` — accepted for backward compatibility (docs and
      scripts reference it); wiring is already the default, so alone it is
      a no-op.
    * ``--wire-agents --select a,b`` (or just ``--select a,b``) — wire only
      the named agents.
    * ``--all`` — accepted for backward compatibility; wiring already covers
      all unwired agents, so it is a no-op.
    * ``--precise`` — use individual ``vesma/vesma_*`` tokens instead of
      the ``vesma/*`` wildcard.
    * ``--prune-duplicates`` — prune-only repair run: move the stamped
      ``vesma-*`` duplicates out of ``~/.agents/skills/`` into a
      timestamped backup dir (MOVE, never delete; a re-run with nothing
      to prune is a safe no-op). Skips deploy, MCP registration and
      wiring; incompatible with ``--target`` (the pruned surface is the
      shared ``agents`` compat layer, not a per-harness target).
    * ``--no-mcp``, ``--dry-run``, ``--home`` — unchanged.

    There is NO interactive prompt anywhere in the default path (owner
    ruling, board card ``vesma-integration-setup-default-all``). A failure
    on one target is reported loudly and never blocks the remaining
    targets (issue #448).

    Exit codes: ``0`` success, ``1`` a target had issues, ``3`` the A1
    redirect-refresh live gate — a live plugin carrier serving a surface
    is OLDER than this release, so the refresh belongs to the owning
    channel (``plugin-sync install`` / the hub release train); the gate
    reports the exact command per surface and never auto-executes it
    (Phase 2 decides auto-execution).
    """
    if wire_agents and no_wire_agents:
        console.print("[red]--wire-agents and --no-wire-agents are mutually exclusive.[/red]")
        raise typer.Exit(1)
    if prune_duplicates and target:
        console.print(
            "[red]--prune-duplicates prunes the shared ~/.agents/skills surface only "
            "— --target does not apply.[/red]"
        )
        raise typer.Exit(1)
    if prune_duplicates:
        # Honest flag accounting (P3-review tail): prune-only mode skips
        # deploy/MCP/wiring entirely — an explicitly passed deploy-related
        # flag is a silent no-op no longer, it gets one warning line.
        ignored = [
            flag
            for flag, given in (
                ("--no-mcp", no_mcp),
                ("--wire-agents", wire_agents),
                ("--precise", precise),
            )
            if given
        ]
        if ignored:
            console.print(
                f"[yellow]⚠ {' '.join(ignored)} ignored in prune-only mode "
                "(no deploy, no MCP registration, no wiring happens).[/yellow]"
            )
        _run_skill_prune(home=home, dry_run=dry_run)
        return

    # §3.C-1 carrier-shadow fail-close (M-slice): a bare setup (no explicit
    # target — none given or the literal 'all') never deploys the flat
    # layer beside an undetected carrier layout; --target <name> overrides.
    if not target or all(t.strip().lower() == "all" for t in target):
        _reject_carrier_shadow(home)

    targets = _resolve_targets(target, home)
    if not targets:
        return

    mgr = _manager(home=home)
    failed: list[str] = []
    results: list[DeployResult] = []

    for name in targets:
        if dry_run:
            console.print(f"[cyan][dry-run][/cyan] Would set up target: [bold]{name}[/bold]")
        else:
            console.print(f"Setting up target: [bold]{name}[/bold]")

        try:
            result = mgr.setup(
                name,
                dry_run=dry_run,
                register_mcp=not no_mcp,
                vesma_bin=vesma_bin,
            )
        except Exception as exc:
            console.print(f"[red]✗ Target {name}: {exc}[/red]")
            failed.append(name)
            continue
        results.append(result)
        _print_deploy_result(result, dry_run=dry_run)

        if result.mcp_note and not result.mcp_registered and not no_mcp and not dry_run:
            failed.append(name)

    # ── Agent MCP wiring (default-on; --no-wire-agents opts out) ────────────
    mode = "precise" if precise else "wildcard"
    if not no_wire_agents:
        agents = detect_agents()
        if not agents:
            console.print(
                f"[yellow]No agents found in {DEFAULT_AGENTS_DIR} — nothing to wire.[/yellow]"
            )
        else:
            if select_agents:
                to_wire = _resolve_agents_to_wire(agents, select=select_agents, wire_all=False)
            else:
                to_wire = [
                    agent for agent in agents if not agent.has_vesma and not agent.uses_tool_profile
                ]
            if to_wire:
                _run_agent_wiring(to_wire, mode=mode, dry_run=dry_run)
            else:
                console.print("[dim]All agents already wired (or skipped via tool_profile).[/dim]")

    # A1 redirect-refresh live gate (6.23.4 Phase 1): stale carrier-owned
    # surfaces must be refreshed through their owning channel — report +
    # exit 3, never auto-executed. Takes precedence over the generic
    # failure exit: the gate IS the reason this run's deploy contract
    # did not complete.
    if _report_carrier_redirects(results):
        raise typer.Exit(3)

    if failed:
        console.print(
            f"\n[yellow]⚠ {len(failed)} target(s) had issues "
            f"({', '.join(failed)}) — see above.[/yellow]"
        )
        raise typer.Exit(1)

    console.print("\n[green]✓[/green] Setup complete.")


@integration_app.command(name="update")
def update_cmd(
    target: Annotated[
        str,
        typer.Option("--target", "-t", help="Target: all | <name> (default: all detected)"),
    ] = "all",
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show what would be updated without writing"),
    ] = False,
    home: Annotated[Path | None, HomeOption] = None,
) -> None:
    """Update already-deployed files to the current package version.

    Uses the version stamp to detect stale files. Only files carrying an
    outdated vesma-integration stamp are touched. Exits ``3`` when a live
    plugin carrier serving a surface is OLDER than this release (the A1
    redirect-refresh gate: the refresh belongs to the owning channel —
    the report names the exact command; nothing is auto-executed), and
    exits ``3`` on the M-slice §3.C-1 carrier-shadow refusal: a bare run
    (no explicit ``--target``, including the literal ``all``) against a
    home with undetected carrier-like store evidence + stamped flat
    copies deploys nothing and names the diagnostics/override path.
    """
    if target.strip().lower() == "all":
        _reject_carrier_shadow(home)

    targets = _resolve_targets(target, home)
    if not targets:
        return

    mgr = _manager(home=home)
    results: list[DeployResult] = []
    for name in targets:
        console.print(f"Updating target: [bold]{name}[/bold]")
        result = mgr.update(name, dry_run=dry_run)
        results.append(result)
        _print_deploy_result(result, dry_run=dry_run)

    # A1 redirect-refresh live gate (6.23.4 Phase 1) — report + exit 3.
    if _report_carrier_redirects(results):
        raise typer.Exit(3)

    # cli-audit 2026-10-08 (P3): a dry run must not claim completion.
    if dry_run:
        console.print("\n[cyan]✓[/cyan] Preview complete — nothing written.")
    else:
        console.print("\n[green]✓[/green] Update complete.")


@integration_app.command(name="prune")
def prune_cmd(
    home: Annotated[
        Path | None,
        typer.Option(
            "--home",
            help="Prune exactly this home (writes stay inside it — the backup "
            "root is <home>/.local/share/vesma/backups/skills-prune-<UTC>).",
        ),
    ] = None,
    all_homes: Annotated[
        bool,
        typer.Option(
            "--all-homes",
            help="Sweep every home known_homes() discovers (primary + container "
            "up-search + distrobox siblings + configured extras). DRY-RUN BY "
            "DEFAULT — records nothing; pass --yes to apply across the machine.",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show what would move without writing"),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            help="With --all-homes: apply the plan (write) across all discovered homes.",
        ),
    ] = False,
) -> None:
    """Move stamped ``vesma-*`` skill duplicates out of the flat surfaces.

    The standalone repair verb (M-slice §3.D, replacing the string-only
    agents-scope of ``setup --prune-duplicates`` — which stays a working
    alias): over the registry-derived flat-skills table (every skills
    deploy surface in ``targets.yaml`` plus the retired legacy paths),
    relocating CLI-minted duplicates (name ``vesma-*`` AND a valid
    ``vesma-integration`` stamp — foreign names, unstamped files and
    symlinked directories are never ours and never move) into ONE
    timestamped backup root per home and run. MOVE, never delete:
    recovery is moving the directory back. Idempotent: a clean sweep
    creates no backup directory at all.

    Agents-class extension (HIM wave 2026-12-24): the registry-derived
    flat-AGENTS table (every ``agents`` deploy surface in
    ``targets.yaml``) rides the same mover, but ONLY while a live plugin
    carrier bundles the agents payload — without that private layer the
    flat agent files are the legitimate fallback surface, never victims.

    Selection is EXPLICIT by contract: ``--home <H>`` prunes exactly H
    (writing unless ``--dry-run``); ``--all-homes`` plans every known
    home and only writes with ``--yes``. A bare run with neither is
    refused — the same trap the 2026-12-23 sweep had to work around:
    cross-environment repair names its surface first.
    """
    if all_homes and home is not None:
        console.print("[red]--home and --all-homes are mutually exclusive.[/red]")
        raise typer.Exit(1)
    if not all_homes and home is None:
        console.print(
            "[red]prune requires an explicit surface: --home <H> (exactly that home) "
            "or --all-homes (plan across the machine; add --yes to apply).[/red]"
        )
        raise typer.Exit(1)
    if all_homes:
        apply = yes and not dry_run
        console.print(
            f"[dim]homes discovered: {len(known_homes(home))}"
            + ("" if apply else " — dry-run plan, nothing is written (add --yes to apply)")
            + "[/dim]"
        )
        total = 0
        for candidate in known_homes(home):
            total += _print_prune_report(candidate, dry_run=not apply, label=True)
        if apply:
            console.print(f"[green]✓[/green] Machine sweep done: {total} duplicate(s) moved.")
        else:
            console.print(
                f"[cyan]✓[/cyan] Dry-run plan complete: {total} duplicate(s) would move "
                "(nothing written — re-run with --yes to apply)."
            )
        return
    if home is None:
        console.print("[red]✗ prune requires --home or --all-homes[/red]")
        raise typer.Exit(2)
    _print_prune_report(home, dry_run=dry_run)


@integration_app.command(name="verify")
def verify_cmd(
    target: Annotated[
        str,
        typer.Option("--target", "-t", help="Target: all | <name> (default: all detected)"),
    ] = "all",
    home: Annotated[Path | None, HomeOption] = None,
) -> None:
    """Compare deployed files against the shipped pack.

    Reports: installed (version), stale, missing. Exits 0 if all current,
    exits 1 if any stale or missing files are found.
    """
    targets = _resolve_targets(target, home)
    if not targets:
        return

    mgr = _manager(home=home)
    cfg = load_targets(home=home)
    has_issues = False

    for name in targets:
        result = mgr.verify(name)
        _print_verify_result(result)

        # Memory-switch precedence (ADR-0034 MS-0): show the active mode
        # per wired harness so the operator always sees what governs the
        # relationship between the harness canon and the vesma pack.
        tgt = cfg.get(name)
        if tgt is not None:
            console.print(f"  precedence: {tgt.precedence}")

        if result.stale_count > 0 or result.missing_count > 0:
            has_issues = True
            console.print(
                f"  [yellow]{result.stale_count} stale, {result.missing_count} missing[/yellow]"
            )

    # ── Agent wiring section (informational — does not affect exit code) ────
    # Agent wiring status is reported here for visibility, but it does not
    # change the verify exit code. The dedicated ``vesma doctor`` check
    # governs the wiring health gate. This keeps ``verify`` focused on file
    # staleness/missing, which is what CI pipelines expect.
    agent_summary = verify_agents()
    if agent_summary.total > 0:
        console.print(
            f"\nAgents:        [green]{agent_summary.wired}[/green]/"
            f"{agent_summary.total} wired, "
            f"[dim]{agent_summary.skipped_tool_profile} skipped (tool_profile)[/dim], "
            f"[yellow]{agent_summary.unwired} unwired[/yellow], "
            f"[red]{agent_summary.errors} errors[/red]"
        )
        if agent_summary.unwired_names:
            preview = ", ".join(agent_summary.unwired_names[:10])
            more = (
                f" ... and {len(agent_summary.unwired_names) - 10} more"
                if len(agent_summary.unwired_names) > 10
                else ""
            )
            console.print(f"  Unwired:     {preview}{more}")
        if agent_summary.unwired > 0:
            console.print("  [dim]Run `vesma integration setup` to wire.[/dim]")

    if has_issues:
        console.print(
            "\n[yellow]⚠ Stale or missing files detected. "
            "Run [bold]vesma integration update[/bold] to fix.[/yellow]"
        )
        raise typer.Exit(1)
    else:
        console.print("\n[green]✓[/green] All files current.")


@integration_app.command(name="uninstall")
def uninstall_cmd(
    target: Annotated[
        str,
        typer.Option("--target", "-t", help="Target: all | <name> (default: all detected)"),
    ] = "all",
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show what would be removed without deleting"),
    ] = False,
    home: Annotated[Path | None, HomeOption] = None,
) -> None:
    """Remove ONLY files carrying the pack's version stamp (both generations).

    User-created files are never deleted. Also unregisters the MCP server
    entry the pack registered (foreign entries are never touched). Lists
    what was removed (or would be removed with ``--dry-run``).
    """
    targets = _resolve_targets(target, home)
    if not targets:
        return

    mgr = _manager(home=home)
    total_removed = 0
    total_skipped = 0

    for name in targets:
        prefix = "[dry-run] " if dry_run else ""
        console.print(f"{prefix}Uninstalling from target: [bold]{name}[/bold]")
        result = mgr.uninstall(name, dry_run=dry_run)

        if result.mcp_note:
            icon = "[green]✓[/green]" if result.mcp_unregistered else "[dim]·[/dim]"
            console.print(f"  {icon} MCP: {result.mcp_note}")

        if result.removed:
            removed_label = "Would remove" if dry_run else "Removed"
            console.print(f"  [green]{removed_label} ({len(result.removed)}):[/green]")
            for p in result.removed:
                console.print(f"    ✗ {p}")
            total_removed += len(result.removed)
        else:
            console.print("  [dim]No stamped files found.[/dim]")

        if result.skipped_user_files:
            console.print(f"  [dim]Skipped user files ({len(result.skipped_user_files)}):[/dim]")
            for p in result.skipped_user_files[:10]:
                console.print(f"    ✓ {p} (no stamp)")
            if len(result.skipped_user_files) > 10:
                console.print(f"    ... and {len(result.skipped_user_files) - 10} more")
            total_skipped += len(result.skipped_user_files)

    prefix = "[dry-run] " if dry_run else ""
    if dry_run:
        # cli-audit 2026-10-08 (P1 #8): a dry run used to claim "Uninstall
        # complete: 119 files removed" while nothing was deleted — the plan
        # and the done-deed must never share one wording.
        console.print(
            f"\n[cyan]✓[/cyan] Dry run complete: would remove {total_removed} files, "
            f"{total_skipped} user files would be preserved (nothing deleted — "
            "re-run without --dry-run to apply)."
        )
    else:
        console.print(
            f"\n{prefix}[green]✓[/green] Uninstall complete: "
            f"{total_removed} files removed, {total_skipped} user files preserved."
        )
