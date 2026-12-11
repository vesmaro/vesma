"""``vesma graph`` — project-graph registration lifecycle (#450/#454).

Operator/agent commands around the PG2 registration table:

* ``vesma graph register <project> <root>`` — register a project root
  without the Python REPL (the agent-facing twin of the
  ``vesma_register_project`` MCP tool, #454).
* ``vesma graph repoint <project> <new-root>`` — re-point a GHOST
  registration (root moved on disk) at its new location, purging the
  stale index (#450).
* ``vesma graph delete <project>`` — drop a project's graph index; a
  GHOST registration (root gone on disk) is removed ENTIRELY — index
  and registration row — behind the evidence gate (``--force`` plus
  ``--confirm-name`` echoing the project name).

All are thin adapters over :class:`vesma.codegraph.service.
CodeGraphService` — the confinement gates (existing dir, marker-or-
``.git``, not ``$HOME``/fs-root, one-root-one-graph), the PG7
attribution binding and the audit trail live in the service, exactly
like the MCP surface. A service refusal prints its reason and exits 1
(loud, never a traceback).
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any

import typer
from rich.console import Console

from vesma.cli._manager import get_manager

console = Console()

graph_app = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    name="graph",
    help=(
        "Project-graph registration lifecycle (register / repoint / delete).\n\n"
        "Registers a project root on disk so the code-graph tools can index "
        "and search it: `register` creates the registration, `repoint` moves "
        "it when the checkout moved (ghost root), `delete` removes it. "
        "`--agent` attributes each mutation in the audit trail."
    ),
    no_args_is_help=True,
)

#: Default audit actor for CLI invocations (the human at the terminal —
#: PG7 attribution is binding even without a calling agent).
CLI_ACTOR = "cli-operator"

ConfigOption = typer.Option(None, "--config", "-c", help="Path to config.yaml")


def _service(config: str | None) -> Any:
    """Build the graph service over the CLI manager singleton."""
    from vesma.codegraph.service import get_graph_service

    return get_graph_service(get_manager(config))


def _refused(exc: Exception) -> None:
    """Print a service refusal and exit non-zero (loud, no traceback)."""
    console.print(f"[red]refused:[/red] {exc}")
    raise typer.Exit(1) from exc


#: The ghost-gate refusal's REST/MCP kwarg spellings → the CLI flags that
#: carry the same meaning on this surface (cli-audit 2026-10-08 P2). The
#: confirm_name value itself is preserved; only the parameter names are
#: translated.
_MCP_CONFIRM_RE = re.compile(r"\bconfirm=true\b")
_MCP_CONFIRM_NAME_RE = re.compile(r"\bconfirm_name=('([^']*)'|\"([^\"]*)\")")


def _to_cli_gate_syntax(exc: Exception) -> Exception:
    """Rewrite MCP-kwarg gate syntax in a refusal message to CLI flags.

    ``pass confirm=true and confirm_name='proj' (echo of the project name)``
    becomes ``pass --force and --confirm-name 'proj'``. Non-gate refusals
    pass through untouched.
    """
    msg = _MCP_CONFIRM_RE.sub("--force", str(exc))
    msg = _MCP_CONFIRM_NAME_RE.sub(lambda m: f"--confirm-name '{m.group(2) or m.group(3)}'", msg)
    msg = msg.replace(" (echo of the project name)", "")
    if msg == str(exc):
        return exc  # not a gate refusal — pass through
    return type(exc)(msg)


@graph_app.command(name="register")
def register_cmd(
    project: Annotated[str, typer.Argument(help="Project id or name to register.")],
    root: Annotated[str, typer.Argument(help="Absolute path to the project root on disk.")],
    agent: Annotated[
        str, typer.Option("--agent", help="Audit actor (PG7 attribution).")
    ] = CLI_ACTOR,
    config: str = ConfigOption,
) -> None:
    """Register a project root for the code graph (#454).

    The root must exist, be an absolute path, carry a packaging manifest
    or a .git, and not be $HOME/the filesystem root. Idempotent when the
    same root is already registered (audit manual-register-reused).
    Explicit registration does NOT count against auto_register_max_projects.
    """
    from vesma.codegraph.service import GraphToolError

    try:
        # source="operator" (#464 P2-1): the CLI is the operator's call
        # path — registration here is never gated by
        # code_graph.agent_registration (that gate bounds the MCP agent
        # path only; the service default is source="agent").
        result = _service(config).register_project(project, root, agent=agent, source="operator")
    except GraphToolError as exc:
        _refused(exc)
    console.print(
        f"[green]{result['status']}[/green] project {result['project']!r} "
        f"at {result['root']}" + (f" — {result['note']}" if result.get("note") else "")
    )
    console.print("[dim]next: vesma mcp / vesma_index_project to build the graph[/dim]")


@graph_app.command(name="repoint")
def repoint_cmd(
    project: Annotated[str, typer.Argument(help="Project id or name (the ghost).")],
    new_root: Annotated[str, typer.Argument(help="Absolute path to the moved root.")],
    agent: Annotated[
        str, typer.Option("--agent", help="Audit actor (PG7 attribution).")
    ] = CLI_ACTOR,
    reason: Annotated[
        str, typer.Option("--reason", help="Audit reason (default: graph-repoint).")
    ] = "graph-repoint",
    config: str = ConfigOption,
) -> None:
    """Re-point a ghost registration at its moved root (#450).

    The old root is gone on disk, so indexing is stuck; this rewrites the
    registration's root, purges the stale index (it describes the OLD
    tree — derived, rebuildable data) and leaves the next index run to
    rebuild fresh. Audited as action 'repoint'.
    """
    from vesma.codegraph.service import GraphToolError

    try:
        result = _service(config).repoint_project(project, new_root, agent=agent, reason=reason)
    except GraphToolError as exc:
        _refused(exc)
    console.print(
        f"[green]{result['status']}[/green] project {result['project']!r} "
        f"at {result['root']}"
        + (
            f" ({result['purged_nodes']} stale nodes purged)"
            if result.get("status") == "repointed"
            else ""
        )
    )
    if result.get("status") == "repointed":
        console.print("[dim]next: index the project to rebuild the graph[/dim]")


@graph_app.command(name="delete")
def delete_cmd(
    project: Annotated[str, typer.Argument(help="Project id or name to delete.")],
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Required to delete a GHOST registration (registered root missing on disk).",
        ),
    ] = False,
    confirm_name: Annotated[
        str | None,
        typer.Option(
            "--confirm-name",
            help="Echo of the project name — required together with --force for a ghost.",
        ),
    ] = None,
    agent: Annotated[
        str, typer.Option("--agent", help="Audit actor (PG7 attribution).")
    ] = CLI_ACTOR,
    reason: Annotated[
        str, typer.Option("--reason", help="Audit reason (default: graph-delete).")
    ] = "graph-delete",
    config: str = ConfigOption,
) -> None:
    """Delete a project's graph index (#450 family).

    A LIVE registration (root exists on disk) loses only its derived
    index — the registration row stays. A GHOST (registered root gone
    from disk) is removed ENTIRELY — index and registration row —
    behind the evidence gate: ``--force`` plus ``--confirm-name
    <project>`` echoing the name. Audited as action 'delete' (ghost-gate
    refusals: 'delete-refused').
    """
    from vesma.codegraph.service import GraphToolError

    try:
        result = _service(config).delete_graph_project(
            project, agent=agent, reason=reason, confirm=force, confirm_name=confirm_name
        )
    except GraphToolError as exc:
        # cli-audit 2026-10-08 (P2): the service layer's ghost-gate refusal
        # names the REST/MCP kwargs (confirm=true / confirm_name=…) — that
        # syntax does not exist on the CLI, where the gate is spelled
        # --force / --confirm-name. Translate the tokens for this surface;
        # the message body stays service-owned (single source of truth).
        _refused(_to_cli_gate_syntax(exc))
    console.print(
        f"[green]{result['status']}[/green] project {result['project']!r} "
        f"({result['deleted_nodes']} nodes)"
        + (" — ghost registration removed" if result.get("ghost") else "")
    )
    if result.get("ghost"):
        console.print(
            "[dim]the registration row is gone; "
            "'vesma graph register' brings it back when needed[/dim]"
        )


@graph_app.command(name="grant")
def grant_cmd(
    roots: Annotated[
        list[str],
        typer.Argument(
            help=(
                "One or more ZONES to open for the service user — top-level "
                "directories such as ~/LABs: everything under a granted zone is "
                "natively visible to the graph."
            )
        ),
    ],
    service_user: Annotated[
        str, typer.Option("--service-user", help="The system user the vesma service runs as.")
    ] = "vesma",
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print the plan without touching anything.")
    ] = False,
    config: str = ConfigOption,
) -> None:
    """Open one or more ZONES for the graph service user (card 991c7347,
    owner directive 2026-12-11: «нативно видеть любые проекты»).

    Grant TOP-LEVEL directories (~/LABs, ~/WORK, …) — every project tree
    under a granted zone works natively, no per-project grants. The
    private home itself (mode 700) is the only wall, so its traverse-only
    (--) entry is part of every plan: that is what lets the service reach
    the zone at all. No sudo; revoke is multi-zone safe (a shared chain
    entry stays until the last zone using it is revoked). Honest
    trade-off: the service user can read world-readable files under your
    home; private files (0600/0700) stay private.
    """
    from vesma.codegraph.acl_grant import GrantError, _zone_key, grant_zones

    try:
        rows = grant_zones(roots, service_user=service_user, dry_run=dry_run)
    except GrantError as exc:
        _refused(exc)
    canonical = [_zone_key(root) for root in roots]
    console.print("zones (as granted, canonical): " + ", ".join(canonical))
    for row in rows:
        console.print(f"  {row['action']:<28} {row['spec']:<12} {row['path']}")
    console.print(
        "[dim]note: the service user can now read world-readable files under your home; "
        "private files (0600/0700) stay private[/dim]"
    )
    console.print(f"[dim]revert: vesma graph revoke {' '.join(canonical)}[/dim]")


@graph_app.command(name="revoke")
def revoke_cmd(
    roots: Annotated[
        list[str],
        typer.Argument(help="The zone(s) to close again (the ones you granted)."),
    ],
    service_user: Annotated[
        str, typer.Option("--service-user", help="The system user the vesma service runs as.")
    ] = "vesma",
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print the plan without touching anything.")
    ] = False,
    config: str = ConfigOption,
) -> None:
    """Close one or more granted ZONES for the graph service user.

    The revoke is multi-zone safe: an ACL entry another still-granted
    zone needs (the home traverse keystone, a shared ancestor) stays in
    place until the LAST zone using it is revoked — the granted-zone
    journal (~/.config/vesma/graph-grants.json) decides what is shared.
    The removal spec is name-only (the permission triad is an invalid
    ``setfacl -x`` argument); removal goes through ``distrobox-host-exec``
    inside a container, exactly like the grant."""
    from vesma.codegraph.acl_grant import GrantError, _zone_key, revoke_zones

    try:
        rows, remaining = revoke_zones(roots, service_user=service_user, dry_run=dry_run)
    except GrantError as exc:
        _refused(exc)
    canonical = [_zone_key(root) for root in roots]
    console.print("zones (as revoked, canonical): " + ", ".join(canonical))
    for row in rows:
        console.print(f"  {row['action']:<28} {row['spec']:<12} {row['path']}")
    if remaining:
        console.print(f"[dim]still granted: {', '.join(remaining)}[/dim]")
    else:
        console.print("[dim]no zones left granted for this service user[/dim]")


grants_app = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    help=(
        "Inspect the grants issued to the graph service user.\n\n"
        "The journal (~/.config/vesma/graph-grants.json) lives on the HOST home — "
        "one ledger shared by every box and the host. `grants list` verifies each "
        "recorded zone LIVE with getfacl: granted, MISSING or drifted (the perms "
        "changed by other means), and the home traverse keystone is reported "
        "alongside. The transport is chosen per environment — the command works "
        "natively on the host and inside distrobox alike."
    ),
)


@grants_app.command(name="list")
def grants_list_cmd(
    service_user: Annotated[
        str, typer.Option("--service-user", help="The system user the vesma service runs as.")
    ] = "vesma",
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit the grants state as JSON (for scripting).")
    ] = False,
    config: str = ConfigOption,
) -> None:
    """Show every issued grant as it stands NOW (owner directive
    2026-12-11: «просматривать, какие доступы выданы»).

    The journal records what was granted; getfacl verifies what still IS:
    each zone is reported ``granted``, ``MISSING`` or ``drifted`` (the
    perms changed by other means), and the home traverse keystone is
    reported alongside. Works natively on the host and inside distrobox
    (the transport is chosen per environment)."""
    from vesma.codegraph.acl_grant import list_grants

    result = list_grants(service_user=service_user)
    if json_output:
        console.print_json(json.dumps(result))
        return
    console.print(f"service user: {service_user} (uid {result['uid']})")
    home_row = result["home"]
    console.print(f"  {home_row['state']:<28} {home_row['spec']:<12} {home_row['path']}")
    zones = result["zones"]
    if not zones:
        console.print("[dim]no zones recorded in the grants journal[/dim]")
        return
    for row in zones:
        console.print(f"  {row['state']:<28} {row['spec']:<12} {row['path']}")


graph_app.add_typer(grants_app, name="grants")
