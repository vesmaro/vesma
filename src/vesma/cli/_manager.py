"""Shared singleton manager accessor for CLI subcommands.

Extracted from ``cli/main.py`` to break a circular import:
``main`` imports ``export_cmd`` / ``import_cmd`` at module load (to register
the Typer sub-apps), and those modules imported ``get_manager`` from
``main`` — forming a cycle that left mypy unable to resolve the sub-app
types. By moving the accessor here, subcommand modules import from this
leaf module instead, and ``main.py`` re-exports ``get_manager`` for
backward compatibility.
"""

from __future__ import annotations

import sys
from pathlib import Path

import typer
from pydantic import ValidationError

from vesma.config import (
    LegacyConfigError,
    LegacyStoreForkRefused,
    Settings,
    find_config_file,
    load_settings,
)
from vesma.manager import MemoryManager

_manager: MemoryManager | None = None

#: A config-validation report is bounded: header + up to 3 error lines +
#: remediation = 5 lines (QA B-5 2026-12-25 — a raw pydantic traceback is
#: 79 lines on EVERY manager-creating command).
_MAX_ERROR_DETAIL_LINES = 3


def _render_config_validation_error(exc: ValidationError, config: str | Path | None) -> None:
    """Render a config ``ValidationError`` as ≤5 clean stderr lines.

    QA B-5 (2026-12-25): an unknown top-level config key printed a 79-line
    pydantic traceback on every command that creates the manager. The
    CLI-boundary contract is now a bounded, actionable report — offending
    key NAMES (never values, per the config privacy contract), the error
    essence, and one remediation line — then exit 1. The validation
    SEMANTICS are untouched: :func:`vesma.config.load_settings` still
    raises the raw :class:`pydantic.ValidationError` (fail-closed, typed
    for doctor/API/tests; forward-compat warn-not-die is a separate wave),
    this boundary only re-renders it.
    """
    errors = exc.errors()
    found = find_config_file(config)
    where = (
        str(found)
        if found is not None
        else "no config file on the search path — check VESMA_* env overrides"
    )
    top_level_extras = [
        str(err["loc"][0])
        for err in errors
        if err.get("type") == "extra_forbidden" and len(err.get("loc", ())) == 1
    ]
    if top_level_extras and len(top_level_extras) == len(errors):
        # The unknown-top-key class: every error is a forbidden extra
        # input, so one aggregate line names them all.
        keys = ", ".join(f"'{key}'" for key in top_level_extras)
        print(
            f"vesma: invalid config ({where}) — unknown config key(s): "
            f"{keys} — Extra inputs are not permitted",
            file=sys.stderr,
        )
        print(
            "  fix: remove or rename the key(s) — check docs / run "
            "`vesma config validate` / `vesma doctor` (Config skew check) "
            "/ align CLI and config versions",
            file=sys.stderr,
        )
        return
    print(
        f"vesma: invalid config ({where}) — {len(errors)} validation error(s):",
        file=sys.stderr,
    )
    if len(errors) > _MAX_ERROR_DETAIL_LINES:
        for err in errors[:2]:
            loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
            print(f"  - {loc}: {err.get('msg', '')} [{err.get('type', '')}]", file=sys.stderr)
        print(
            f"  - … +{len(errors) - 2} more — run `vesma config validate` for the full list",
            file=sys.stderr,
        )
    else:
        for err in errors:
            loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
            print(f"  - {loc}: {err.get('msg', '')} [{err.get('type', '')}]", file=sys.stderr)
    print(
        "  fix: remove unknown key(s) or correct the listed values — run "
        "`vesma config validate` / `vesma doctor` (Config skew check) / "
        "align CLI and config versions",
        file=sys.stderr,
    )


def load_settings_or_exit(config: str | Path | None = None) -> Settings:
    """CLI settings loader: config failures render as a bounded stderr report.

    The typed :class:`LegacyStoreForkRefused` (fork refusal, ADR-0044 gate 5)
    and :class:`LegacyConfigError` (legacy config detected) exceptions stay
    typed for doctor/API/tests, but the interactive CLI must answer with a
    single actionable line — never a rich traceback panel (this typer version
    pretty-prints any non-Exit exception, ClickException included).

    A raw pydantic :class:`ValidationError` (genuine typo / unknown key —
    QA B-5) renders as ≤5 lines: offending key names, the error essence and
    one remediation line, exit 1. Fail-closed semantics unchanged.
    """
    try:
        return load_settings(config)
    except (LegacyConfigError, LegacyStoreForkRefused) as exc:
        print(f"vesma: {exc} [{exc.code}]", file=sys.stderr)
        raise typer.Exit(1) from exc
    except ValidationError as exc:
        _render_config_validation_error(exc, config)
        raise typer.Exit(1) from exc


def get_manager(config: str | None = None) -> MemoryManager:
    """Return the process-wide :class:`MemoryManager` singleton.

    The first call constructs the manager from ``config`` (or the default
    config discovery path). Subsequent calls return the cached instance,
    ignoring the ``config`` argument — matching the original ``main.py``
    semantics.
    """
    global _manager
    if _manager is None:
        settings = load_settings_or_exit(config)
        _manager = MemoryManager(settings)
    return _manager


def reset_manager() -> None:
    """Clear the cached singleton. Used by tests that swap configs."""
    global _manager
    _manager = None
