"""``vesma ledger`` — Session Context Ledger CLI (VESMA-R14.1).

The operator surface of the session ledger's hygiene plane (archcom
2026-12-21 contract §3, the SecE P0 set):

* ``status``   — global ledger volume + per-session overview (rows,
  bytes, seq span, roles) for one project or everything. Counters only —
  row CONTENT is never printed.
* ``verify``   — byte-verify one session's rows against their minted
  hashes (the zero-loss check; exit 1 on any mismatch).
* ``purge``    — cascade-purge one session (memories + vectors + FTS +
  counters, journal row without content). Destructive by nature: the
  typed confirmation is required unless ``--force``.
* ``close``    — R14.4 lifecycle closure: flush the ``close`` role and
  run the closure rotation (chain sealed with ``closed_at``, serving
  cursor retired, active pointers rotated). The closed session stops
  being a live serving target; its data is preserved (purge/TTL are
  separate surfaces).
* ``disable`` / ``enable`` — the per-project opt-out plane (the kill
  switch's project leg; the global knob is
  ``vesma.session_ledger.enabled``).

Every command rides the manager facade (``MemoryManager.ledger_*``) —
the one-core-over-three-surfaces pattern; this module holds no ledger
logic of its own.
"""

from __future__ import annotations

from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from vesma.cli._manager import get_manager
from vesma.session_ledger import (
    LedgerCloseForbiddenError,
    LedgerDisabledError,
    is_session_ledger_row,
    ledger_serving_stats,
    ledger_ttl_stats,
)

console = Console()

ledger_app = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    name="ledger",
    help=(
        "Session Context Ledger (VESMA-R14.1).\n\n"
        "Operator hygiene surface: per-session status, byte-verify, "
        "cascade purge and the per-project opt-out. Row content is "
        "never displayed by any command — counters and ids only."
    ),
    no_args_is_help=True,
)


@ledger_app.command("status")
def status(
    config: Annotated[str | None, typer.Option("--config", help="Config file path")] = None,
    project: Annotated[
        str | None, typer.Option("--project", help="Restrict to one project slug")
    ] = None,
    session: Annotated[
        str | None, typer.Option("--session", help="Restrict to one session id")
    ] = None,
) -> None:
    """Ledger volume overview (rows / bytes / sessions — no content).

    Prints the global ledger counters and the per-session rollup (rows,
    bytes, seq span) filtered by --project / --session. Counters only:
    row content is never printed by any ledger command.
    """
    mgr = get_manager(config)
    rows, bytes_total = mgr.sqlite.ledger_totals()
    console.print(f"[bold]session ledger[/bold] enabled={mgr.settings.session_ledger.enabled}")
    console.print(
        f"rows={rows} bytes={bytes_total} "
        f"max_total_bytes={mgr.settings.session_ledger.max_total_bytes} "
        f"ttl_days={mgr.settings.session_ledger.ttl_days} "
        f"redactions_total={mgr.sqlite.ledger_redactions_total()}"
    )
    serving = ledger_serving_stats(mgr)
    ttl = ledger_ttl_stats(mgr)
    console.print(
        f"[bold]serving[/bold] enabled={serving['enabled']} "
        f"decay={serving['decay']} max_consecutive={serving['max_consecutive']} "
        f"served_total={serving['served_total']} "
        f"decayed_total={serving['decayed_total']} "
        f"sticky_skipped_total={serving['sticky_skipped_total']} "
        f"cursor_entries={serving['cursor_entries']} "
        # Flat scalar keys — ``ledger_serving_stats`` carries NO nested dict
        # (the CLI stats renderer flattens one level and a nested dict would
        # leak a raw repr; SecE P1: reading it as ``['vector_plan_cache']
        # ['hits']`` raised KeyError).
        f"vector_plan_cache_hits={serving['vector_plan_cache_hits']} "
        f"vector_plan_cache_misses={serving['vector_plan_cache_misses']}"
    )
    console.print(
        f"[bold]ttl[/bold] cleanup_enabled={ttl['cleanup_enabled']} "
        f"ttl_days={ttl['ttl_days']} runs={ttl['runs']} "
        f"last_run_at={ttl['last_run_at']} "
        f"rows_purged_total={ttl['rows_purged_total']} "
        f"vectors_purged_total={ttl['vectors_purged_total']}"
    )
    if rows == 0:
        return

    # Per-session rollup: iterate candidate rows by tag (the vesma:session
    # tag census is small on operator stores), keep ledger rows only.
    sessions: dict[tuple[str, str], dict[str, int]] = {}
    candidates = mgr.sqlite.list_all(limit=10_000, tags=["vesma:session"], project=project)
    for memory in candidates:
        if not is_session_ledger_row(memory) or not memory.project:
            continue
        envelope = memory.metadata["ledger"]
        row_session = str(envelope.get("session", "?"))
        if session and row_session != session:
            continue
        key = (memory.project, row_session)
        entry = sessions.setdefault(key, {"rows": 0, "bytes": 0, "min_seq": 1 << 30, "max_seq": -1})
        entry["rows"] += 1
        entry["bytes"] += len(memory.content.encode("utf-8"))
        seq = envelope.get("seq")
        if isinstance(seq, int):
            entry["min_seq"] = min(entry["min_seq"], seq)
            entry["max_seq"] = max(entry["max_seq"], seq)

    table = Table(title="ledger sessions")
    table.add_column("project")
    table.add_column("session")
    table.add_column("rows", justify="right")
    table.add_column("bytes", justify="right")
    table.add_column("seq span", justify="right")
    for (proj, sess), entry in sorted(sessions.items()):
        seq_span = f"{entry['min_seq']}..{entry['max_seq']}" if entry["max_seq"] >= 0 else "-"
        table.add_row(proj, sess, str(entry["rows"]), str(entry["bytes"]), seq_span)
    console.print(table)


@ledger_app.command("verify")
def verify(
    session: Annotated[str, typer.Argument(help="Session id to verify")],
    config: Annotated[str | None, typer.Option("--config", help="Config file path")] = None,
    project: Annotated[str, typer.Option("--project", help="Project slug")] = "",
) -> None:
    """Byte-verify one session's ledger rows (exit 1 on mismatch or no rows).

    Recomputes every row's SHA-256 over the bytes at rest and compares
    against the minted ledger.content_hash — the zero-loss check the
    compact flow relies on; a mismatch exits 1 and names the rows.

    A session with ZERO ledger rows exits 1 with a warning, not a green
    ``ok rows=0``: the store keeps no session registry, so rows=0 means
    the id is missing, never flushed, or purged — in every case there is
    nothing to verify and the verification gate must not answer ok on an
    empty proof object (QA sweep 2026-12-25, B-12). A flushed session
    always carries rows (flush refuses an empty batch), so there is no
    "exists but empty" state to distinguish.
    """
    mgr = get_manager(config)
    if not project:
        console.print("[red]--project is required[/red]")
        raise typer.Exit(1)
    result = mgr.ledger_verify(project=project, session=session)
    if result["rows"] == 0:
        console.print(
            f"[yellow]no ledger rows[/yellow] rows=0 for project={project!r} "
            f"session={session!r} — the session is missing, was never flushed, "
            "or was purged; nothing to verify"
        )
        raise typer.Exit(1)
    if result["ok"]:
        console.print(
            f"[green]ok[/green] rows={result['rows']} bytes={result['bytes']} "
            f"seqs_unique={result['seqs_unique']} has_anchor={result['has_anchor']}"
        )
        if result.get("anchor_warning"):
            console.print(f"[yellow]{result['anchor_warning']}[/yellow]")
    else:
        console.print(
            f"[red]FAILED[/red] rows={result['rows']} mismatches={len(result['mismatches'])}"
        )
        for mismatch in result["mismatches"]:
            console.print(f"  {mismatch['memory_id']}: {mismatch['reason']}")
        raise typer.Exit(1)


@ledger_app.command("purge")
def purge(
    session: Annotated[str, typer.Argument(help="Session id to purge")],
    config: Annotated[str | None, typer.Option("--config", help="Config file path")] = None,
    project: Annotated[str, typer.Option("--project", help="Project slug")] = "",
    force: Annotated[bool, typer.Option("--force", help="Skip the typed confirmation")] = False,
) -> None:
    """Cascade-purge one session (rows + vectors + FTS + counters).

    Destructive by nature: the typed session-id confirmation is required
    unless --force. Removes the memory rows, their chunk vectors and the
    FTS entries, journals counters only, and recomputes the byte counter.
    """
    mgr = get_manager(config)
    if not project:
        console.print("[red]--project is required[/red]")
        raise typer.Exit(1)
    if not force:
        confirmation = typer.prompt(
            f"Type the session id to confirm purge of ALL ledger rows for "
            f"project={project!r} session={session!r}"
        )
        if confirmation != session:
            console.print("[red]confirmation mismatch — purge aborted[/red]")
            raise typer.Exit(1)
    result = mgr.ledger_purge(project=project, session=session)
    console.print(
        f"purged rows={result['rows_deleted']} vectors={result['vectors_deleted']} "
        f"cursor_entries={result.get('cursor_entries_removed', 0)} "
        f"ledger_bytes_total={result['ledger_bytes_total']}"
    )


@ledger_app.command("close")
def close(
    session: Annotated[str, typer.Argument(help="Session id to close")],
    config: Annotated[str | None, typer.Option("--config", help="Config file path")] = None,
    project: Annotated[str, typer.Option("--project", help="Project slug")] = "",
    agent: Annotated[str, typer.Option("--agent", help="Agent slug (a-z, 0-9, _, -)")] = "",
    note: Annotated[str, typer.Option("--note", help="Closing note content")] = "Session closed.",
) -> None:
    """Close one session: flush the close role and run the closure rotation.

    Seals the ledger chain (``closed_at`` stamped on every session row),
    retires the session's serving cursor and rotates the active serving
    pointers. The closed session stops being a live serving target while
    its data stays intact — purge and TTL cleanup are separate surfaces
    and no row is deleted by closing.

    The close is identity-bound (SecE P2-1): the ``--agent`` must match
    the session's binding; the first closer of an unbound session becomes
    its binder. A foreign agent closing a bound session exits 1 (403
    class) with the session left untouched. The CLI stays trusted at the
    OS boundary — it runs as the local user, so ``--agent`` is taken at
    face value.
    """
    mgr = get_manager(config)
    if not project:
        console.print("[red]--project is required[/red]")
        raise typer.Exit(1)
    if not agent:
        console.print("[red]--agent is required[/red]")
        raise typer.Exit(1)
    try:
        receipt = mgr.ledger_close(project=project, agent=agent, session=session, close_note=note)
    except LedgerDisabledError as exc:
        # QA sweep 2026-12-25 (B-3): the disabled refusal escaped as a raw
        # traceback; the typed message carries the enable remediation, so
        # print it cleanly and exit 1 like the forbidden case.
        console.print(f"[red]close refused[/red] {exc}")
        raise typer.Exit(1) from exc
    except LedgerCloseForbiddenError as exc:
        console.print(f"[red]close refused[/red] {exc}")
        raise typer.Exit(1) from exc
    closure = receipt.get("closure", {})
    console.print(
        f"closed session={session} stored={receipt['stored']} "
        f"deduplicated={receipt['deduplicated']} "
        f"rows_stamped={closure.get('rows_stamped', 0)} "
        f"cursor_entries_removed={closure.get('cursor_entries_removed', 0)} "
        f"pointers_rotated={closure.get('pointers_rotated', 0)}"
    )


@ledger_app.command("disable")
def disable(
    config: Annotated[str | None, typer.Option("--config", help="Config file path")] = None,
    project: Annotated[str, typer.Option("--project", help="Project slug")] = "",
) -> None:
    """Per-project opt-out: flush refuses, the session-lane stays silent.

    Writes the opt-out key on the meta-table plane (``vesma ledger
    enable`` clears it). The global kill switch
    ``vesma.session_ledger.enabled`` stays authoritative over it.
    """
    if not project:
        console.print("[red]--project is required[/red]")
        raise typer.Exit(1)
    mgr = get_manager(config)
    mgr.ledger_set_project_enabled(project=project, enabled=False)
    console.print(f"session ledger disabled for project={project!r} (per-project opt-out)")


@ledger_app.command("enable")
def enable(
    config: Annotated[str | None, typer.Option("--config", help="Config file path")] = None,
    project: Annotated[str, typer.Option("--project", help="Project slug")] = "",
) -> None:
    """Clear a per-project opt-out (the global knob stays authoritative).

    Deletes the opt-out meta key so flushes are accepted again and the
    session-lane serves this project's own sessions; per-project state
    never overrides the global kill switch in either direction.
    """
    if not project:
        console.print("[red]--project is required[/red]")
        raise typer.Exit(1)
    mgr = get_manager(config)
    mgr.ledger_set_project_enabled(project=project, enabled=True)
    console.print(f"session ledger enabled for project={project!r}")
