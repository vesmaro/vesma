"""Logging configuration for Vesma.

Configures the root logger with a console (stderr) handler and an optional
rotating file handler based on ``Settings.logging``. Also integrates
Uvicorn's loggers so access logs respect the configured level.

Usage::

    from vesma.config import load_settings
    from vesma.logging_setup import setup_logging

    settings = load_settings()
    setup_logging(settings)
"""

from __future__ import annotations

import logging
from io import TextIOWrapper
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING

from vesma.fs_hardening import ensure_private_dir, harden_file

if TYPE_CHECKING:
    from vesma.config import Settings

# Valid log levels — anything outside this set falls back to INFO.
_VALID_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that keeps the log file at 0600.

    Cascade fix 2026-10-09: the log records memory titles/tags, so the
    file must not inherit the writer's umask. ``_open`` runs on every
    open — creation here and the fresh file after each rollover — so a
    best-effort narrow-if-wider after the super call covers both.
    """

    def _open(self) -> TextIOWrapper:
        stream = super()._open()
        harden_file(Path(self.baseFilename))
        return stream


def _resolve_level(level_str: str) -> int:
    """Resolve a level string to a logging constant, defaulting to INFO."""
    upper = level_str.upper().strip()
    if upper in _VALID_LEVELS:
        level: int = getattr(logging, upper)
        return level
    return logging.INFO


class _EarlyDiagnosticsSink(_PrivateRotatingFileHandler):
    """The config-load-time diagnostics sink (see
    :func:`attach_early_diagnostics_sink`). The class identity itself is
    the removal marker: :func:`setup_logging` drops instances of this
    class from the ``vesma`` logger when it configures the real
    handlers."""


def attach_early_diagnostics_sink() -> None:
    """Capture config-load-time diagnostics into the log FILE (owner
    directive 2026-12-11: «вывод должен быть чистым… записи — в логах»).

    Some warnings fire while the config loads — BEFORE any command has
    configured logging (the federation mTLS pinning hint is the visible
    one), so they reach the terminal through logging's ``lastResort``
    stderr fallback and pollute every command's output. Attaching a
    private rotating file handler at the DEFAULT log path to the
    ``vesma`` logger makes those records land in the log file instead;
    :func:`setup_logging` removes this handler again when a command (or
    a long-running surface) configures the real logging. Best-effort:
    an unwritable path silently keeps the old behavior."""
    from vesma.config import LoggingConfig

    path = Path(LoggingConfig().log_file).expanduser()
    try:
        ensure_private_dir(path.parent)
        # Idempotent: repeated invocations (tests, in-process re-runs)
        # must not stack sinks.
        vesma_logger = logging.getLogger("vesma")
        vesma_logger.handlers[:] = [
            h for h in vesma_logger.handlers if not isinstance(h, _EarlyDiagnosticsSink)
        ]
        sink = _EarlyDiagnosticsSink(
            filename=str(path),
            maxBytes=10 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        sink.setLevel(logging.INFO)
        sink.setFormatter(
            logging.Formatter(fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        logging.getLogger("vesma").addHandler(sink)
    except OSError:
        logging.getLogger(__name__).debug("early diagnostics sink unavailable", exc_info=True)


def setup_logging(settings: Settings, *, verbose: bool = False) -> None:
    """Configure root logging from ``settings.logging``.

    Parameters
    ----------
    settings:
        Loaded Vesma settings (``Settings`` instance).
    verbose:
        When True, overrides the configured level to DEBUG (CLI ``--verbose``).
    """
    cfg = settings.logging
    level = logging.DEBUG if verbose else _resolve_level(cfg.level)
    formatter = logging.Formatter(fmt=cfg.format, datefmt=cfg.date_format)

    root = logging.getLogger()
    # Clear existing handlers so repeated calls (e.g. in tests) don't stack.
    root.handlers.clear()
    root.setLevel(level)

    # The early diagnostics sink (attach_early_diagnostics_sink) is now
    # redundant: the real handlers below carry everything it captured.
    vesma_logger = logging.getLogger("vesma")
    vesma_logger.handlers[:] = [
        h for h in vesma_logger.handlers if not isinstance(h, _EarlyDiagnosticsSink)
    ]

    # ── Console handler (stderr) ────────────────────────────────────────
    console = logging.StreamHandler()
    console.setLevel(level)
    console.setFormatter(formatter)
    root.addHandler(console)

    # ── Rotating file handler (optional) ──────────────────────────────────
    if cfg.log_file and str(cfg.log_file).strip():
        log_path: Path = cfg.log_file
        try:
            # Cascade fix 2026-10-09: 0700 on every created level.
            ensure_private_dir(log_path.parent)
            max_bytes = cfg.max_file_size_mb * 1024 * 1024
            file_handler = _PrivateRotatingFileHandler(
                filename=str(log_path),
                maxBytes=max_bytes,
                backupCount=cfg.backup_count,
                encoding="utf-8",
            )
            file_handler.setLevel(level)
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)
        except OSError:
            # If the log directory isn't writable, fall back to stderr-only.
            # Don't crash the server over logging.
            logging.getLogger(__name__).warning(
                "Cannot write log file %s — falling back to stderr only",
                log_path,
            )

    # ── Uvicorn integration ───────────────────────────────────────────────
    # Uvicorn configures its own loggers; bring them in line with our level.
    for uv_name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        uv_logger = logging.getLogger(uv_name)
        uv_logger.handlers.clear()
        uv_logger.setLevel(level)
        uv_logger.propagate = True  # let root handlers emit the records


def quiet_console_records(min_level: int = logging.WARNING) -> None:
    """Raise the CONSOLE handler's level, keep the file handler as configured.

    cli-audit 2026-10-08 (P2, meta-poll): verbose per-entry INFO records
    (hundreds of ``federation_index: refused entry …`` lines on a big
    poll) used to flood the operator's terminal. Diagnostic commands that
    print their own rich summary call this after :func:`setup_logging`:
    INFO/DEBUG detail stays in the log FILE (when configured), while the
    console keeps WARNING+ and the command's summary output.
    """
    for handler in logging.getLogger().handlers:
        # FileHandler (and its rotating subclass) IS a StreamHandler — the
        # file leg must keep its configured level; only the terminal leg
        # (bare StreamHandler → stderr) is raised.
        if isinstance(handler, logging.StreamHandler) and not isinstance(
            handler, logging.FileHandler
        ):
            handler.setLevel(min_level)
