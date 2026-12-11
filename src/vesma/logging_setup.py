"""Logging configuration for Vesma (ADR-0054 — the end-to-end log architecture).

Configures the root logger with a console (stderr) handler and an optional
rotating file handler based on ``Settings.logging``, both behind the
log-masking choke (:mod:`vesma.log_masking`). Also integrates Uvicorn's
loggers so access logs respect the configured level, applies the
component level map, and owns the age-based retention sweeper.

Long-running surfaces (``vesma serve``, ``vesma service run``) pass
``console_mode="auto"``: when stderr is not a TTY (captured by journald)
the console handler is not installed — the core's records land in the
log FILE only, so the file set and the journald set stay disjoint and
the merged view needs no deduplication (ADR-0054 node 4).

Usage::

    from vesma.config import load_settings
    from vesma.logging_setup import setup_logging

    settings = load_settings()
    setup_logging(settings)
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from io import TextIOWrapper
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, Final

from vesma.fs_hardening import ensure_private_dir, harden_file
from vesma.log_masking import MaskingFormatter, mask_log_text

if TYPE_CHECKING:
    from vesma.config import LoggingConfig, Settings

# Valid log levels — anything outside this set falls back to INFO.
_VALID_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}

#: Third-party logger defaults applied at startup UNLESS the operator set
#: an explicit key for them (user keys win — ADR-0054 condition d).
_THIRD_PARTY_LEVEL_DEFAULTS: Final[dict[str, str]] = {
    "uvicorn.access": "WARNING",
    "uvicorn.error": "INFO",
    "httpx": "WARNING",
    "urllib3": "WARNING",
}

#: Third-party namespaces the component map accepts without a warning.
_THIRD_PARTY_ALLOWLIST: Final[frozenset[str]] = frozenset(_THIRD_PARTY_LEVEL_DEFAULTS)

#: Security namespaces with a level FLOOR of WARNING and a ceiling of
#: ERROR: their records must never be drowned in DEBUG noise (floor) and
#: their ERROR audit records must never be silenced by CRITICAL config
#: (ceiling) — the M5 class of ADR-0053 is non-disableable (ADR-0054
#: condition c).
_SECURITY_NAMESPACE_FLOOR: Final[tuple[str, ...]] = ("vesma.codemode", "vesma.audit")

#: Vesma namespace syntax — a component-map key that LOOKS vesma but does
#: not match this shape is a config typo and fails fast.
_VESMA_NAMESPACE_RE: Final[re.Pattern[str]] = re.compile(r"^vesma(\.[a-z0-9_.-]+)?$")

# Standard LogRecord attributes — everything else on a record is an
# ``extra`` field and goes into the JSON ``fields`` object.
_STANDARD_RECORD_ATTRS: Final[frozenset[str]] = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "taskName",
        "message",
        "asctime",
    }
)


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
    a long-running surface) configures the real logging. The sink sits
    behind the masking choke like every other sink (ADR-0054 node 3).
    Best-effort: an unwritable path silently keeps the old behavior."""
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
        sink.setFormatter(MaskingFormatter(fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logging.getLogger("vesma").addHandler(sink)
    except OSError:
        logging.getLogger(__name__).debug("early diagnostics sink unavailable", exc_info=True)


# ── Component level map (ADR-0054 condition d) ─────────────────────────


def _apply_component_levels(cfg: LoggingConfig) -> None:
    """Validate and apply ``logging.components``.

    Fail-fast rules (a silent no-op key is a classic config defect):

    - a key outside the ``vesma.*`` namespace shape AND outside the
      third-party allowlist → WARNING (may be a legitimate library);
    - a ``vesma.*`` key with an invalid LEVEL string → ``ValueError``;
    - a ``vesma.*`` key whose namespace does not exist yet → WARNING
      (vesma loggers are created lazily — the key may legitimately
      precede the first record).

    Security namespaces get a WARNING floor and an ERROR ceiling: more
    verbose than WARNING is forbidden (noise), quieter than ERROR is
    forbidden (the M5 audit class must never be silenced).
    """
    for name, level_str in cfg.components.items():
        upper = level_str.upper().strip()
        if upper not in _VALID_LEVELS:
            raise ValueError(
                f"logging.components[{name}]: unknown level {level_str!r} "
                f"(valid: {', '.join(sorted(_VALID_LEVELS))})"
            )
        if not _VESMA_NAMESPACE_RE.match(name) and name not in _THIRD_PARTY_ALLOWLIST:
            logging.getLogger("vesma.logging_setup").warning(
                "logging.components[%s] names a third-party logger outside the "
                "known allowlist — applying as requested",
                name,
            )
        level: int = getattr(logging, upper)
        for prefix in _SECURITY_NAMESPACE_FLOOR:
            if name == prefix or name.startswith(prefix + "."):
                level = min(max(level, logging.WARNING), logging.ERROR)
                break
        logging.getLogger(name).setLevel(level)
        if name.startswith("vesma.") and name not in logging.root.manager.loggerDict:
            logging.getLogger("vesma.logging_setup").warning(
                "logging.components[%s]: no logger with this namespace exists yet "
                "(vesma loggers are created lazily — the key stays armed)",
                name,
            )
    # Third-party defaults — only for keys the user did NOT set.
    for name, level_str in _THIRD_PARTY_LEVEL_DEFAULTS.items():
        if name not in cfg.components:
            logging.getLogger(name).setLevel(getattr(logging, level_str))


class JsonFormatter(logging.Formatter):
    """Structured JSON line — ``logging.format_kind = "json"`` opt-in.

    Fixed keys: ``ts`` (UTC RFC3339), ``level``, ``name``, ``message``;
    ``req_id`` when the caller passed ``extra={"req_id": …}`` (the
    content-independent correlation id, ADR-0054 condition f); every
    other non-standard record attribute lands in ``fields`` (stringified,
    bounded). The rendered line passes through the masking choke.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="seconds"),
            "level": record.levelname,
            "name": record.name,
            "message": record.getMessage(),
        }
        req_id = getattr(record, "req_id", None)
        if req_id:
            payload["req_id"] = str(req_id)
        fields = {
            key: str(value)[:512]
            for key, value in record.__dict__.items()
            if key not in _STANDARD_RECORD_ATTRS and key != "req_id"
        }
        if fields:
            payload["fields"] = fields
        line = json.dumps(payload, ensure_ascii=False, default=str)
        return mask_log_text(line)


def setup_logging(
    settings: Settings,
    *,
    verbose: bool = False,
    console_mode: str = "always",
) -> None:
    """Configure root logging from ``settings.logging``.

    Parameters
    ----------
    settings:
        Loaded Vesma settings (``Settings`` instance).
    verbose:
        When True, overrides the configured level to DEBUG (CLI ``--verbose``).
    console_mode:
        ``"always"`` installs the stderr console handler (CLI one-shot —
        the default, unchanged behavior); ``"auto"`` installs it only
        when stderr is a TTY (long-running surfaces: under systemd the
        stderr leg is journald and would duplicate the file leg —
        ADR-0054 node 4 mutes it at the source); ``"never"`` skips it.
    """
    if console_mode not in {"always", "auto", "never"}:
        raise ValueError(f"unknown console_mode {console_mode!r}")
    cfg = settings.logging
    level = logging.DEBUG if verbose else _resolve_level(cfg.level)
    # ADR-0054 node 3: console masked = file masked. MaskingFormatter
    # passes the rendered line through the one masking choke.
    formatter: logging.Formatter = (
        MaskingFormatter(fmt=cfg.format, datefmt=cfg.date_format)
        if cfg.masking_enabled
        else logging.Formatter(fmt=cfg.format, datefmt=cfg.date_format)
    )
    if cfg.format_kind == "json":
        formatter = JsonFormatter()  # JsonFormatter always masks.

    root = logging.getLogger()
    # Clear existing handlers so repeated calls (e.g. in tests) don't stack.
    root.handlers.clear()
    root.setLevel(level)

    # Component level map — fail-fast BEFORE any handler mutation.
    _apply_component_levels(cfg)

    # The early diagnostics sink (attach_early_diagnostics_sink) is now
    # redundant: the real handlers below carry everything it captured.
    vesma_logger = logging.getLogger("vesma")
    vesma_logger.handlers[:] = [
        h for h in vesma_logger.handlers if not isinstance(h, _EarlyDiagnosticsSink)
    ]

    # ── Console handler (stderr) ────────────────────────────────────────
    # Node 4: a long-running surface under journald (non-TTY stderr)
    # mutes the console leg — the core's records live in the file only,
    # so file and journald stay disjoint sets.
    if console_mode == "always" or (console_mode == "auto" and sys.stderr.isatty()):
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
    # An explicit logging.components key wins over this default wiring —
    # the component map must not be silently overwritten (ADR-0054 cond d).
    for uv_name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        if uv_name in cfg.components:
            continue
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


# ── Retention (ADR-0054 node 2 — age-based sweeper) ─────────────────────


@dataclass
class RetentionReport:
    """Outcome of one retention sweep — fail-loud, never raises."""

    files_removed: int = 0
    bytes_freed: int = 0
    failures: list[str] = field(default_factory=list)


#: Retention loop cadence (ADR-0054 node 2: start + every 24h).
RETENTION_INTERVAL_S: Final[int] = 24 * 60 * 60


def run_log_retention(settings: Settings, *, now: float | None = None) -> RetentionReport:
    """Remove rotated log files older than ``logging.retention_days``.

    Only the ROTATED files (``<name>.log.N``) of the active log
    directory are candidates — the live file is never touched here (the
    rotating handler owns it). The directory comes from
    ``LoggingConfig.log_file`` — already profile-agnostic (layout v1.5
    and v2 both resolve it). ``retention_days = 0`` disables the sweep.
    Failures are collected, never raised: the caller logs them
    (fail-loud) and the service keeps running.
    """
    cfg = settings.logging
    report = RetentionReport()
    if cfg.retention_days <= 0:
        return report
    log_path = Path(cfg.log_file).expanduser()
    directory = log_path.parent
    cutoff = (now if now is not None else time.time()) - cfg.retention_days * 86400
    try:
        candidates = sorted(directory.glob(f"{log_path.name}.*"))
    except OSError as exc:
        report.failures.append(f"cannot list {directory}: {exc}")
        return report
    for candidate in candidates:
        # Rotated files only: ``vesma.log.1`` … — never the live file,
        # never another surface's file.
        if not re.fullmatch(rf"{re.escape(log_path.name)}\.\d+", candidate.name):
            continue
        try:
            stat = candidate.stat()
        except OSError as exc:
            report.failures.append(f"cannot stat {candidate.name}: {exc}")
            continue
        if stat.st_mtime >= cutoff:
            continue
        try:
            candidate.unlink()
        except OSError as exc:
            report.failures.append(f"cannot remove {candidate.name}: {exc}")
            continue
        report.files_removed += 1
        report.bytes_freed += stat.st_size
    return report


_retention_thread: threading.Thread | None = None


def start_retention_loop(settings: Settings) -> None:
    """Run the retention sweep at service start, then every 24 hours.

    A daemon thread owns the cadence (ADR-0054 node 2: cleanup runs in
    the service cycle; the CLI NEVER calls this). Failures are logged
    as WARNINGs — fail-loud, non-fatal. One loop per process: a second
    call while one is running is a no-op.
    """
    global _retention_thread
    if _retention_thread is not None and _retention_thread.is_alive():
        return
    logger = logging.getLogger("vesma.logging_setup")

    def _loop() -> None:
        while True:
            report = run_log_retention(settings)
            if report.failures:
                for failure in report.failures:
                    logger.warning("log retention failure: %s", failure)
            if report.files_removed:
                logger.info(
                    "log retention removed %d file(s), freed %d bytes",
                    report.files_removed,
                    report.bytes_freed,
                )
            time.sleep(RETENTION_INTERVAL_S)

    _retention_thread = threading.Thread(target=_loop, name="vesma-log-retention", daemon=True)
    _retention_thread.start()
