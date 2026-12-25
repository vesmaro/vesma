"""``vesma doctor`` CLI subcommand — health check.

Runs a series of checks against the local Vesma installation and reports
status. Exit codes:

* 0 — all checks pass
* 1 — one or more checks failed
* 2 — one or more checks warn (e.g. stale integration) but nothing is broken
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tomllib
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, get_args

import typer
import yaml
from pydantic import BaseModel
from rich.console import Console
from rich.table import Table
from rich.text import Text

from vesma import __version__
from vesma.config import load_settings

logger = logging.getLogger(__name__)
console = Console()

doctor_app = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    name="doctor",
    help=(
        "Run Vesma health checks (config, vault, DB, pending refine queue, MCP, "
        "integration, completion, tags).\n\n"
        "One pass over the local installation: every check reports PASS, WARN "
        "or FAIL with a concrete fix hint. Exit 0 = healthy, 1 = at least one "
        "FAIL, 2 = warnings only. `doctor paths` prints just the paths table. "
        "Also registered as `vesma system doctor` (the same pass; it checks "
        "the USER profile's paths, and under root it names them loudly)."
    ),
    no_args_is_help=False,
)


# ── Check result model ────────────────────────────────────────────────────────


class CheckStatus(StrEnum):
    PASS = "pass"  # nosec B105 — status enum value, not a password
    WARN = "warn"
    FAIL = "fail"
    #: The check does not apply to this machine (e.g. agent wiring without a
    #: Copilot install). Neutral like PASS — contributes nothing to the exit
    #: code; the point is to keep machine-specific noise out of WARN.
    SKIP = "skip"


@dataclass
class CheckResult:
    name: str
    status: CheckStatus
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


# ── Individual checks ─────────────────────────────────────────────────────────


def _check_config() -> CheckResult:
    """Config loads and is valid."""
    try:
        settings = load_settings()
        settings.resolve_paths()
    except Exception as exc:  # doctor must report, not crash
        # Typed legacy-era guards carry a stable diagnostic code — print it
        # with the message so the fix hint is greppable (home-flip contract).
        code = getattr(exc, "code", None)
        detail = f"{code}: load failed: {exc}" if code else f"load failed: {exc}"
        return CheckResult("Config", CheckStatus.FAIL, detail)
    # cli-audit 2026-10-08 (P1 #10): the reported path must be the file
    # load_settings ACTUALLY loaded (VESMA_CONFIG → ./config.yaml →
    # ~/.vesma/config.yaml), not a hardcoded guess.
    from vesma.config import find_config_file

    cfg_path = find_config_file() or Path.home() / ".vesma" / "config.yaml"
    # Card 8ff219e5: config.yaml can carry provider API keys — a
    # group/other-readable mode is a loud WARN with the exact fix, never
    # a silent pass (WARN class, softer than the service doctor's DR-01
    # FAIL for env files: a world-readable main config is common and
    # fixable in place, and the doctor gate must not brick on it).
    try:
        cfg_mode = cfg_path.stat().st_mode & 0o777
    except OSError:
        cfg_mode = None  # explicit path that failed to load already FAILed above
    if cfg_mode is not None and cfg_mode & 0o077:
        return CheckResult(
            "Config",
            CheckStatus.WARN,
            f"{cfg_path} (valid, but group/other-readable — mode {cfg_mode:04o}); "
            f"the file can carry API keys — tighten: chmod 600 {cfg_path}",
            extra={"settings": settings},
        )
    return CheckResult(
        "Config",
        CheckStatus.PASS,
        f"{cfg_path} (valid)",
        extra={"settings": settings},
    )


def _nested_section_model(annotation: Any) -> type[BaseModel] | None:
    """The BaseModel subclass a Settings section field carries.

    Unwraps ``Optional[...]``/union annotations; plain-dict sections
    (``policies``, ``components``) and scalars return ``None`` — their
    sub-keys are arbitrary by type and never skew evidence.
    """
    for candidate in (annotation, *get_args(annotation)):
        if isinstance(candidate, type) and issubclass(candidate, BaseModel):
            return candidate
    return None


def _config_skew_keys(raw: dict[str, Any]) -> list[str]:
    """Dotted config keys the CURRENT Settings schema refuses (version-skew).

    The incident class (2026-12-24, kgate): the 6.24.0 daemon wrote its
    new ``session_ledger`` section into the shared ``config.yaml``; the
    6.23.5 CLI on the same file died at Settings construction (pydantic
    ``extra_forbidden``) and the plugin connector died with it — the
    session only recovered through a CLI self-update. The probe walks the
    raw yaml against THIS CLI's schema:

    * top-level keys — ``Settings`` is ``extra="forbid"`` (pydantic-
      settings default), so ANY unknown section is a crash on an older
      CLI reading the same file;
    * sub-keys of known sections whose model is itself ``extra="forbid"``
      — a newer daemon appending knobs into an existing forbid section
      crashes the older CLI the same way.

    Sections that ignore extras are skipped on purpose: their unknown
    sub-keys are forward-compatible by design (the honest asymmetry —
    the daemon can add them, an older CLI will not fall over). The
    extra modes are read off the models at call time, never assumed.
    """
    from vesma.config import Settings

    unknown: list[str] = []
    fields = Settings.model_fields
    if Settings.model_config.get("extra", "ignore") == "forbid":
        unknown.extend(key for key in raw if key not in fields)
    for key, value in raw.items():
        section = fields.get(key)
        if section is None or not isinstance(value, dict):
            continue
        model = _nested_section_model(section.annotation)
        if model is None or model.model_config.get("extra", "ignore") != "forbid":
            continue
        unknown.extend(f"{key}.{sub}" for sub in value if sub not in model.model_fields)
    return unknown


def _check_config_skew() -> CheckResult:
    """Config version-skew: this CLI vs the keys the config file carries.

    The probe complements the Config check (which validates the file
    AGAINST THIS CLI — it cannot see a file written by a NEWER version
    without failing on load) by reading the raw yaml and comparing the
    key SET with the schema. Unknown keys mean a NEWER CLI wrote them:
    any older CLI on this machine reading the same shared config will
    refuse to start (the kgate incident class). The detail always names
    the CLI version (importlib.metadata) and the config schema version —
    none exists today, so the compare is the key set itself.
    """
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as dist_version

    from vesma.config import find_config_file

    try:
        path = find_config_file()
    except Exception as exc:  # doctor reports, doesn't crash
        return CheckResult("Config skew", CheckStatus.FAIL, f"config path probe failed: {exc}")
    if path is None:
        return CheckResult(
            "Config skew",
            CheckStatus.SKIP,
            "no config file on this profile — built-in defaults, skew not applicable",
        )
    cli_version = __version__
    with suppress(PackageNotFoundError):  # an ephemeral source-tree run keeps __version__
        cli_version = dist_version("vesma")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return CheckResult(
            "Config skew",
            CheckStatus.SKIP,
            f"{path} unreadable ({exc}) — the Config check reports the load "
            "failure; skew not assessable",
        )
    if not isinstance(raw, dict):
        return CheckResult(
            "Config skew",
            CheckStatus.SKIP,
            f"{path} is not a mapping — skew not assessable",
        )
    schema_note = f"CLI v{cli_version}; config schema version: none (key-set compare)"
    unknown = _config_skew_keys(raw)
    if unknown:
        shown = unknown[:8]
        more = f" (+{len(unknown) - 8} more)" if len(unknown) > 8 else ""
        listing = ", ".join(shown) + more
        return CheckResult(
            "Config skew",
            CheckStatus.WARN,
            f"{path} carries keys this CLI does not know ({listing}) — a CLI older "
            "than the version that introduced them refuses to start on this config "
            "(pydantic extra_forbidden; the plugin connector dies with it). Update: "
            f"`vesma self-update --scope user --yes` [{schema_note}]",
        )
    return CheckResult(
        "Config skew",
        CheckStatus.PASS,
        f"{path} matches this CLI's schema ({len(raw)} top-level key(s)) [{schema_note}]",
    )


def _check_data_dir(settings: Any) -> CheckResult:
    """Data dir exists and is writable."""
    data_dir = settings.vesma.data_dir
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        test_file = data_dir / ".vesma_doctor_write_test"
        test_file.write_text("ok", encoding="utf-8")
        test_file.unlink()
    except OSError as exc:
        return CheckResult("Data dir", CheckStatus.FAIL, f"{data_dir} not writable: {exc}")

    # Size estimate.
    try:
        total = sum(f.stat().st_size for f in data_dir.rglob("*") if f.is_file())
        size_mb = total / (1024 * 1024)
        size_str = f"{size_mb:.1f} MB"
    except OSError:
        size_str = "size unknown"

    return CheckResult("Data dir", CheckStatus.PASS, f"{data_dir} (writable, {size_str})")


def _check_store_db_files(settings: Any) -> CheckResult:
    """No DB-filename split-brain: one memories DB per data dir.

    Incident 2026-12-17: with a legacy-named ``mnemos.db`` and a 6.x
    ``vesma.db`` in the same data dir, ``serve`` opened one file while CLI
    tools created/answered from the other — writes landed in one store
    while reads answered from the other, and each face reported healthy
    stats. Fail loudly while the condition holds.
    """
    data_dir = settings.vesma.data_dir
    current = data_dir / "vesma.db"
    legacy = data_dir / "mnemos.db"

    def _memories_count(path: Any) -> int | None:
        if not path.exists():
            return None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
            try:
                if (
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
                    ).fetchone()
                    is None
                ):
                    return None
                return int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
            finally:
                conn.close()
        except sqlite3.Error:
            return None

    cur_rows = _memories_count(current)
    leg_rows = _memories_count(legacy)

    if cur_rows is not None and leg_rows is not None:
        return CheckResult(
            "Store DB files",
            CheckStatus.WARN,
            f"split-brain risk: both {current.name} ({cur_rows} memories) and {legacy.name} "
            f"({leg_rows} memories) exist in {data_dir} — serve and CLI tools may open "
            "different files; unify on vesma.db and rename the legacy file aside",
        )
    if leg_rows is not None:
        return CheckResult(
            "Store DB files",
            CheckStatus.WARN,
            f"{legacy.name} ({leg_rows} memories) uses the 6.0-era filename — the CLI "
            f"defaults to {current.name} and may create a parallel store; rename it to "
            "vesma.db so every face opens the same file",
        )
    if cur_rows is None:
        return CheckResult(
            "Store DB files",
            CheckStatus.WARN,
            f"no memories DB found at {data_dir} (expected {current.name})",
        )
    return CheckResult("Store DB files", CheckStatus.PASS, f"{current.name} ({cur_rows} memories)")


def _check_vault(settings: Any) -> CheckResult:
    """Vault path exists, is writable, and count markdown files."""
    vault = settings.vesma.vault_path
    try:
        vault.mkdir(parents=True, exist_ok=True)
        test_file = vault / ".vesma_doctor_write_test"
        test_file.write_text("ok", encoding="utf-8")
        test_file.unlink()
    except OSError as exc:
        return CheckResult("Vault", CheckStatus.FAIL, f"{vault} not writable: {exc}")

    note_count = sum(1 for _ in vault.rglob("*.md"))
    return CheckResult("Vault", CheckStatus.PASS, f"{vault} (writable, {note_count} notes)")


def _check_sqlite(settings: Any) -> CheckResult:
    """SQLite DB exists, opens, and reports row count.

    Documented Stage 1 remainder (ArchCom 2026-10-20): the count includes
    tombstoned rows (aggregates are not filtered in the MVP).
    """
    db_path = settings.db_path
    if not db_path.exists():
        return CheckResult(
            "SQLite DB",
            CheckStatus.WARN,
            f"{db_path} (missing — run `vesma add` to create)",
        )
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute("SELECT COUNT(*) FROM memories").fetchone()
            count = row[0] if row else 0
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return CheckResult("SQLite DB", CheckStatus.FAIL, f"{db_path} (error: {exc})")
    return CheckResult("SQLite DB", CheckStatus.PASS, f"{db_path} (healthy, {count:,} entries)")


def _check_vector_store(settings: Any) -> CheckResult:
    """Vector store DB exists, opens, reports embedding count + vintage.

    Vintage mismatch (ADR-0021 embedder swap): rows whose metadata
    ``model_fingerprint`` differs from the fingerprint of the configured
    embedder were cut by another embedding geometry. Mixing spaces in
    one index silently degrades vector search; the background heal
    sweeper re-embeds them gradually, or `vesma reindex` rebuilds in
    one pass. Diagnostics only — the doctor never re-embeds.
    """
    vectors_path = settings.vesma.data_dir / "vectors.db"
    if not vectors_path.exists():
        return CheckResult(
            "Vector store",
            CheckStatus.WARN,
            f"{vectors_path} (missing — created on first add)",
        )

    # Current embedder identity WITHOUT loading a provider session (the
    # nano leg only hashes the bundled artifact file).
    try:
        from vesma.embeddings import config_fingerprint

        current_fp: str | None = config_fingerprint(settings.embedding)
    except Exception as exc:  # doctor must report, not crash
        logger.debug("doctor embedder fingerprint unavailable: %s", exc)
        current_fp = None

    try:
        conn = sqlite3.connect(str(vectors_path))
        try:
            # The table name is `embeddings` in the current VectorStore schema.
            row = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()
            count = row[0] if row else 0
            metadata_rows = (
                conn.execute("SELECT metadata FROM embeddings").fetchall() if count else []
            )
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return CheckResult("Vector store", CheckStatus.FAIL, f"{vectors_path} (error: {exc})")

    vintage_stale = 0
    if current_fp is not None and metadata_rows:
        for (raw_meta,) in metadata_rows:
            try:
                meta = json.loads(raw_meta) if raw_meta else {}
            except (json.JSONDecodeError, TypeError):
                meta = {}
            if not isinstance(meta, dict) or meta.get("model_fingerprint") != current_fp:
                # Missing key = pre-fingerprint vintage (pre round-3 swap).
                vintage_stale += 1

    if vintage_stale:
        return CheckResult(
            "Vector store",
            CheckStatus.WARN,
            f"{vectors_path} (healthy, {count:,} embeddings, "
            f"{vintage_stale:,} cut by another embedder — the background heal "
            "re-embeds them gradually; `vesma reindex` rebuilds in one pass)",
        )
    detail_suffix = "" if current_fp is None else ", vintage current"
    return CheckResult(
        "Vector store",
        CheckStatus.PASS,
        f"{vectors_path} (healthy, {count:,} embeddings{detail_suffix})",
    )


def _check_mcp_transport() -> CheckResult:
    """Import smoke-check for the MCP transport module (#185, direction C).

    The MCP SDK major bump (1.x → 2.x) removed the 1.x decorator API; a
    version/SDK mismatch previously killed the stdio transport *silently*
    (the CLI kept working, so nothing surfaced the breakage). This check
    imports ``vesma.mcp_server`` — which exercises the full
    ``mcp`` SDK import surface — and reports the exact failure with the
    remediation hint, so a broken transport is loud, not silent.
    """
    try:
        import vesma.mcp_server

        tools: list[str] = []
        # Best-effort tool-count probe; failures here fall back to the
        # plain import result (the tool manifest needs settings/DB access).
        try:
            import asyncio

            manifest = asyncio.run(vesma.mcp_server.list_tools())
            tools = [t.name for t in manifest]
        except Exception as exc:  # pragma: no cover — depends on local env
            logger.debug("doctor tool-manifest probe skipped: %s", exc)
        sdk = mcp_sdk_version()
        detail = (
            f"vesma.mcp_server imports OK (SDK {sdk})"
            if not tools
            else f"vesma.mcp_server imports OK (SDK {sdk}, {len(tools)} tools listed)"
        )
        return CheckResult("MCP transport", CheckStatus.PASS, detail)
    except ImportError as exc:
        return CheckResult(
            "MCP transport",
            CheckStatus.FAIL,
            f"MCP transport broken: {exc}; reinstall the package "
            "(pip install --force-reinstall vesma) — mcp is a core "
            "dependency since 4.1.0; required range mcp>=2.2,<3.0",
        )
    except AttributeError as exc:
        # Classic 1.x-decorator-on-2.x-SDK (or vice versa) signature break.
        return CheckResult(
            "MCP transport",
            CheckStatus.FAIL,
            f"MCP transport broken: {exc!r} — the installed mcp SDK version "
            "does not match vesma.mcp_server (expects mcp>=2.2,<3.0); "
            "reinstall the package (pip install --force-reinstall vesma) "
            "or fix the installed mcp SDK version",
        )
    except Exception as exc:  # doctor reports, doesn't crash
        return CheckResult(
            "MCP transport",
            CheckStatus.FAIL,
            f"MCP transport broken: unexpected {type(exc).__name__}: {exc}; "
            "reinstall vesma (mcp is a core dependency since 4.1.0; "
            "required range mcp>=2.2,<3.0)",
        )


def mcp_sdk_version() -> str:
    """Return the installed mcp SDK version, or '?' when not importable."""
    try:
        from importlib.metadata import PackageNotFoundError
        from importlib.metadata import version as _pkg_version

        return _pkg_version("mcp")
    except PackageNotFoundError:  # pragma: no cover — mcp absent
        return "not installed"
    except Exception:  # pragma: no cover — metadata unreadable
        return "?"


def _mcp_keys_seen(path: Path, mcp_format: str | None) -> frozenset[str] | None:
    """Vesma server keys present in a registry MCP config file.

    Returns ``None`` when the file exists but cannot be parsed (corrupt
    JSON/TOML, non-UTF-8) — the check must not claim evidence either
    way. Otherwise a subset of {``vesma``}: 6.0 is the clean sheet — the
    legacy ``mnemos`` key is foreign data and never counts as ours (#467
    dual period closed with the 5.x line).

    The lookup shape comes from the target's registry ``mcp.format`` —
    never guessed from the filename: ``codex`` is TOML with servers
    under ``[mcp_servers.<key>]``; ``zcode`` nests them under
    ``mcp.servers``; ``opencode`` maps server names DIRECTLY under the
    top-level ``mcp`` key; ``vscode`` (the VS Code editor "Local harness"
    schema, upstream-deprecated — removal Feb 2027) uses a top-level
    ``servers`` map; every other JSON format uses the top-level
    ``mcpServers``.
    """
    from vesma.cli.integration import CODEX_MCP_ROOT, MCP_SERVER_KEY

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None

    servers: Any = None
    if mcp_format == "codex":
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return None
        servers = data.get(CODEX_MCP_ROOT)
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return None
        if isinstance(data, dict):
            if mcp_format == "zcode":
                mcp = data.get("mcp")
                servers = mcp.get("servers") if isinstance(mcp, dict) else None
            elif mcp_format == "opencode":
                servers = data.get("mcp")
            elif mcp_format == "vscode":
                servers = data.get("servers")
            else:
                servers = data.get("mcpServers")

    if not isinstance(servers, dict):
        return frozenset()
    return frozenset(k for k in (MCP_SERVER_KEY,) if k in servers)


def _legacy_mcp_key_present(path: Path, mcp_format: str | None) -> bool:
    """Whether a legacy ``mnemos`` server entry sits in the config file.

    Diagnostics only (rebrand sweep v2, Zone A): the legacy key is foreign
    data — it never counts as a vesma registration — but the doctor names
    it so the operator can clean the stale entry up. Unparseable files
    answer ``False`` (nothing to claim).
    """
    from vesma.cli.integration import CODEX_MCP_ROOT

    legacy_key = "mnemos"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False

    servers: Any = None
    if mcp_format == "codex":
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return False
        servers = data.get(CODEX_MCP_ROOT)
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return False
        if isinstance(data, dict):
            if mcp_format == "zcode":
                mcp = data.get("mcp")
                servers = mcp.get("servers") if isinstance(mcp, dict) else None
            elif mcp_format == "opencode":
                servers = data.get("mcp")
            elif mcp_format == "vscode":
                servers = data.get("servers")
            else:
                servers = data.get("mcpServers")

    return isinstance(servers, dict) and legacy_key in servers


def _check_mcp_server() -> CheckResult:
    """Check every registry MCP surface for a Vesma server entry (#467).

    Registry-driven (ADR-0024 — no hardcoded paths): every target in
    ``integrations/targets.yaml`` that declares an ``mcp.config`` is
    scanned with its declared format. Only the ``vesma`` key counts as a
    registration (6.0 clean sheet); a stale legacy ``mnemos`` entry is
    reported as a diagnostic so the operator can remove it. The pi target
    has no server key — its deployed TypeScript bridge IS the
    registration. Report-only: this check never writes or migrates configs.
    """
    from vesma.cli.integration import (
        MCP_SERVER_KEY,
        ZCODE_CARRIER_TARGETS,
        load_targets,
        read_stamp,
    )

    try:
        cfg = load_targets()
    except Exception as exc:  # doctor reports, doesn't crash
        return CheckResult("MCP server", CheckStatus.FAIL, f"targets.yaml load failed: {exc}")

    notes: list[str] = []
    absent = 0
    vesma_seen = False
    legacy_seen = False
    mcp_surfaces = 0
    zcode_cfg_path: Path | None = None
    for target in cfg.targets:
        if target.mcp_config is None:
            continue
        mcp_surfaces += 1
        path = target.mcp_config
        if target.name == "zcode":
            zcode_cfg_path = target.mcp_config
        if target.mcp_format == "pi":
            # The TypeScript bridge is the registration itself — presence
            # is the wiring, there is no server key inside.
            if path.exists():
                notes.append(f"{target.name}: MCP bridge deployed ({path})")
                vesma_seen = True
            else:
                absent += 1
            continue
        if not path.exists():
            absent += 1
            continue
        seen = _mcp_keys_seen(path, target.mcp_format)
        if seen is None:
            notes.append(f"{target.name}: config unreadable ({path})")
        elif MCP_SERVER_KEY in seen:
            notes.append(f"{target.name}: vesma key ({path})")
            vesma_seen = True
        else:
            notes.append(f"{target.name}: config without a vesma entry ({path})")
        if seen is not None and _legacy_mcp_key_present(path, target.mcp_format):
            notes.append(
                f"{target.name}: stale legacy mnemos key — no longer supported, "
                "re-run `vesma integration setup` to register under vesma"
            )
            legacy_seen = True

    # Legacy well-known VS Code editor surface (single-carrier, owner-
    # ratified 2026-12-08): the editor-side "Local harness" mcp.json —
    # upstream-DEPRECATED, removal announced for Feb 2027 — is NO LONGER a
    # registration carrier: the Copilot harness config below is the only
    # user-level one. A vesma key found here is a STALE entry left by older
    # releases or the legacy script; it is reported as informational,
    # non-blocking wording whose prescription is CONDITIONAL on the
    # generic-copilot target being detected (6.23.4 doctor-honesty wave):
    # the cleanup leg only runs for a detected target, so an undetected
    # machine gets the honest "no command reaches it until the Phase 2
    # heal" wording instead of a lying «run update». A clean surface gets
    # NO vesma note at all — the file is still scanned for the legacy
    # pre-rebrand diagnostic. Scanned only when the file exists, so MCP-less
    # registries stay "n/a" green.
    from vesma.cli.memory_status import COPILOT_MCP_CONFIG, VSCODE_MCP_CONFIG

    vscode_cfg = VSCODE_MCP_CONFIG.expanduser()
    if vscode_cfg.exists():
        mcp_surfaces += 1
        seen = _mcp_keys_seen(vscode_cfg, "vscode")
        if seen is None:
            notes.append(
                f"vscode-editor (Local harness; upstream removal Feb 2027): "
                f"config unreadable ({vscode_cfg})"
            )
        elif MCP_SERVER_KEY in seen:
            # Stale single-carrier data, not a registration: never sets
            # vesma_seen (the harness config below decides the verdict).
            # Honest prescription (6.23.4 doctor-honesty wave): the entry
            # is removed by the generic-copilot cleanup leg, which only
            # runs for a DETECTED generic-copilot target — the default
            # `update` (all detected) and an explicit `--target` are both
            # skipped for an undetected target, so the prescription is
            # conditional instead of blanket-lying.
            gc_target = cfg.get("generic-copilot")
            if gc_target is not None and gc_target.is_detected():
                notes.append(
                    "vscode-editor: stale vesma entry — single-carrier since 6.x; "
                    "run `vesma integration update --target generic-copilot` to remove "
                    "(the target is detected on this machine)"
                )
            else:
                notes.append(
                    "vscode-editor: stale vesma entry — single-carrier since 6.x; "
                    "NO `vesma integration` command reaches it while generic-copilot "
                    "is undetected (detect path ~/.config/Code/User/prompts missing) — "
                    "and `vesma doctor heal` does NOT remove MCP records either (config "
                    "files are forbidden to the healer, HIM contract §5); the entry "
                    "lives until upstream removal (editor removal announced Feb 2027) "
                    "or manual removal — `vesma integration update --target "
                    "generic-copilot` removes it once the target is detected"
                )
        if seen is not None and _legacy_mcp_key_present(vscode_cfg, "vscode"):
            notes.append(
                "vscode-editor (Local harness; upstream removal Feb 2027): "
                "stale legacy mnemos key — no longer supported"
            )
            legacy_seen = True

    # First-class Copilot harness surface (2026-12 Agent Host shift): the
    # Copilot harness's user MCP config (~/.copilot/mcp-config.json,
    # top-level mcpServers, auto-discovery default-on) — the ONLY user-level
    # carrier since single-carrier (owner-ratified 2026-12-08; the
    # generic-copilot target declares mcp.disabled and its legacy editor
    # surface above is cleaned, not written). Scanned only when the file
    # exists (report-only: the check never creates configs).
    copilot_cfg = COPILOT_MCP_CONFIG.expanduser()
    if copilot_cfg.exists():
        mcp_surfaces += 1
        seen = _mcp_keys_seen(copilot_cfg, "agents")
        if seen is None:
            notes.append(f"copilot (harness): config unreadable ({copilot_cfg})")
        elif MCP_SERVER_KEY in seen:
            notes.append(f"copilot (harness): vesma key ({copilot_cfg})")
            vesma_seen = True
        else:
            notes.append(f"copilot (harness): config without a vesma entry ({copilot_cfg})")
        if seen is not None and _legacy_mcp_key_present(copilot_cfg, "agents"):
            notes.append("copilot (harness): stale legacy mnemos key — no longer supported")
            legacy_seen = True

    # Plugin carriers (owner-ratified bootstrap-plugin design, 2026-12-08;
    # Phase 1 cross-home probe, 6.23.4): when a vesma plugin carrier is
    # installed ANYWHERE on this machine (any known home, any store face),
    # the plugin IS the MCP carrier for its faces — the CLI does not write
    # duplicate user-config entries alongside it. Report-only: an
    # informational note here, the verdict above unchanged (the harness
    # config still decides); a host carrying BOTH the carrier and a user
    # entry is flagged for reconciliation — non-blocking, the entry is
    # never auto-removed here (reconciliation semantics belong to the
    # wrapper/bootstrap contract). Machine-level since the cross-home
    # probe: a carrier in a distrobox sibling home is named WITH its home
    # so the note cannot be mistaken for a local one.
    from vesma.cli.integration import discover_carriers

    sightings = discover_carriers(Path.home())
    carrier_homes = {str(Path.home())}

    def _where(home: Path) -> str:
        return "" if str(home) in carrier_homes else f" in {home}"

    vscode_carriers = [s for s in sightings if s.face == "vscode"]
    if vscode_carriers:
        s = vscode_carriers[0]
        version = f", v{s.carrier.version}" if s.carrier.version else ""
        notes.append(
            f"copilot: plugin carrier detected (agent-plugins/vesma{version}"
            f"{_where(s.home)}) — user MCP not written"
        )
        if copilot_cfg.exists() and MCP_SERVER_KEY in (_mcp_keys_seen(copilot_cfg, "agents") or ()):
            # M-slice E: a cross-home reconciliation line must name WHERE
            # the carrier lives — an operator on the served home cannot
            # act on a sighting that silently belongs to another box.
            notes.append(
                f"both plugin carrier{_where(s.home)} and user entry present — consider "
                "`vesma integration update` reconciliation"
            )

    copilot_store_carriers = [s for s in sightings if s.face == "copilot-store"]
    if copilot_store_carriers:
        s = copilot_store_carriers[0]
        version = f", v{s.carrier.version}" if s.carrier.version else ""
        notes.append(
            f"copilot (harness store): plugin carrier detected "
            f"(installed-plugins/vesma{version}{_where(s.home)}) — user MCP not written"
        )

    # zcode-family carrier (one-organism wave, 2026-12-11): the hub plugin in
    # the zcode harness cache owns MCP registration for the zcode and agents
    # targets — any vesma record in their harness configs is the vestige class
    # of the zcode dedup (incident 9e3d363f). Report-only, same semantics as
    # the copilot carrier note above: presence + a reconciliation flag when a
    # stale harness entry coexists with the carrier. Never auto-removed here.
    zcode_carriers = [s for s in sightings if s.face == "zcode-cache"]
    if zcode_carriers:
        s = zcode_carriers[0]
        zversion = f", v{s.carrier.version}" if s.carrier.version else ""
        notes.append(
            f"zcode: plugin carrier detected (agent-plugins/vesma{zversion}"
            f"{_where(s.home)}) — harness MCP not written"
        )
        zcode_cfg = (
            zcode_cfg_path
            if zcode_cfg_path is not None
            else Path.home() / ".zcode" / "cli" / "config.json"
        )
        if zcode_cfg.exists() and MCP_SERVER_KEY in (_mcp_keys_seen(zcode_cfg, "zcode") or ()):
            notes.append(
                f"both zcode plugin carrier{_where(s.home)} and a harness-config vesma "
                "entry present — consider `vesma integration update` reconciliation"
            )
        # Flat-skills reconciliation (carrier-skills wave, 2026-12-14): the
        # carrier carries the SAME skills the CLI once deployed flat — a
        # stamped flat copy left in a zcode-family skills directory is the
        # resurrection class (the 6.21.0 self-update re-deploy minted them
        # back beside the live carrier). Registry-driven scan, stamped-only
        # (files without the vesma-integration stamp are never ours and are
        # not reported); report-only, same reconciliation semantics as the
        # note above — `vesma integration update` removes them.
        for carrier_target in sorted(ZCODE_CARRIER_TARGETS):
            tgt = cfg.get(carrier_target)
            skills_dir = tgt.deploy_map.get("skills") if tgt is not None else None
            if skills_dir is None or not skills_dir.is_dir():
                continue
            stamped = [
                path
                for path in sorted(skills_dir.rglob("*"))
                if path.is_file()
                and path.name != ".gitkeep"
                and read_stamp(path.read_text(encoding="utf-8", errors="replace")) is not None
            ]
            if stamped:
                # M-slice E.1 conditioned prescription: the bare
                # ``vesma integration update`` this note used to recommend
                # is (a) exactly what the §3.C carrier-shadow gate now
                # refuses on a home whose carrier the detectors miss, and
                # (b) never reaches an UNDETECTED target's surface — so
                # cross-home sightings name the carrier's HOME and the
                # executable command its HOME/TARGET; an undetected
                # target additionally names the heal alternative (the
                # healer relocates stamped copies on the bounded
                # HEALABLE_SURFACES table, mv-only recoverable backups).
                cross_home = _where(s.home) != ""
                undetected = tgt is not None and not tgt.is_detected()
                if cross_home:
                    note = (
                        f"{carrier_target}: {len(stamped)} stamped flat skill(s) in "
                        f"{skills_dir} beside the plugin carrier in {s.home} — reconcile "
                        f"via `vesma integration update --home {Path.home()} "
                        f"--target {carrier_target}`"
                    )
                    if undetected:
                        # Review P3-1: the executable-looking command still
                        # SKIPS an undetected target — the honest note must
                        # say so and route that case to the healer.
                        note += (
                            "; NOTE the target is not detected on this home — that update "
                            "skips it, relocate the stamped copies via `vesma doctor heal` "
                            "(dry-run default, mv-only backups) instead"
                        )
                    notes.append(note)
                elif undetected:
                    notes.append(
                        f"{carrier_target}: {len(stamped)} stamped flat skill(s) in "
                        f"{skills_dir} beside the plugin carrier — the target is not "
                        "detected, `vesma integration update` skips it; relocate the "
                        "stamped copies via `vesma doctor heal` (dry-run default, "
                        "mv-only backups)"
                    )
                else:
                    notes.append(
                        f"{carrier_target}: {len(stamped)} stamped flat skill(s) in "
                        f"{skills_dir} beside the plugin carrier — consider "
                        "`vesma integration update` reconciliation"
                    )

    if vesma_seen:
        extra = f" ({absent} registry surface(s) absent)" if absent else ""
        suffix = " — stale legacy mnemos key present (see notes)" if legacy_seen else ""
        return CheckResult("MCP server", CheckStatus.PASS, "; ".join(notes) + extra + suffix)
    if mcp_surfaces == 0:
        # The pack declares no MCP-config surfaces at all (minimal/fake
        # packs, MCP-less registries): nothing to verify, never a warning —
        # otherwise --fix would "register" against paths this registry
        # does not describe.
        return CheckResult(
            "MCP server",
            CheckStatus.PASS,
            "registry declares no MCP-config surfaces — check not applicable",
        )
    prefix = "; ".join(notes) + " — " if notes else ""
    return CheckResult(
        "MCP server",
        CheckStatus.WARN,
        prefix + "not registered in any known harness — run `vesma integration setup`",
    )


def _cap_listing(lines: list[str], cap: int = 5) -> str:
    """Render a capped ``target: path`` listing for a check detail.

    Empty input → empty string. Otherwise an indented block with at most
    ``cap`` lines plus a ``…and N more`` tail when truncated.
    """
    if not lines:
        return ""
    shown = lines[:cap]
    more = len(lines) - len(shown)
    body = "\n".join(f"  {line}" for line in shown)
    if more > 0:
        body += f"\n  …and {more} more"
    return "\n" + body


def _check_integration() -> CheckResult:
    """Verify integration layer: installed version + stale status."""
    try:
        from vesma.cli.integration import DeployStatus, IntegrationManager, load_targets

        mgr = IntegrationManager(version=__version__)
        cfg = load_targets()
        detected = cfg.detected()
    except Exception as exc:  # doctor reports, doesn't crash
        return CheckResult("Integration", CheckStatus.FAIL, f"init failed: {exc}")

    if not detected:
        return CheckResult(
            "Integration",
            CheckStatus.WARN,
            "no agent harnesses detected — run `vesma integration detect`",
        )

    # Aggregate verify across all detected targets, keeping the concrete
    # missing/stale file paths so the report names WHERE to look, not just
    # how many files are affected. Stale files split by the SAME classes
    # the HIM surfaces section uses (6.23.4 doctor-honesty wave) — the
    # prescriptions differ per class and each one must be operationally
    # TRUE: in-pack outdated files are refreshed by `update`; orphans
    # (stamped, no longer in the pack) are REMOVED by `update` for the
    # detected targets it processes (verify and orphan removal scan the
    # same destinations — live-verified 2026-12-18), so the honest orphan
    # prescription names the per-target command, never a blanket claim.
    from vesma.cli.integration import NOT_IN_PACK_SOURCE

    total_stale = 0
    total_missing = 0
    missing_lines: list[str] = []
    inpack_lines: list[str] = []
    orphan_lines: list[str] = []
    target_notes: list[str] = []
    for target in detected:
        target_notes.append(f"{target.name} ({target.precedence})")
        try:
            result = mgr.verify(target.name)
            total_stale += result.stale_count
            total_missing += result.missing_count
            missing_lines.extend(
                f"{target.name}: {f.destination}"
                for f in result.files
                if f.status == DeployStatus.MISSING
            )
            inpack_lines.extend(
                f"{target.name}: {f.destination}"
                for f in result.files
                if f.status == DeployStatus.STALE and f.source != NOT_IN_PACK_SOURCE
            )
            orphan_lines.extend(
                f"{target.name}: {f.destination}"
                for f in result.files
                if f.status == DeployStatus.STALE and f.source == NOT_IN_PACK_SOURCE
            )
        except Exception as exc:  # one target failing shouldn't abort
            logger.warning("integration verify failed for target %s: %s", target.name, exc)
            total_missing += 1

    stale_listings = _cap_listing(inpack_lines) + _cap_listing(orphan_lines)

    # Collision class (owner word 2026-12-23, «частное над общим»): an
    # artefact name (skill or agent) living on BOTH the proven private
    # carrier layer and a shared-generic flat surface is a DEFECT state,
    # visible in every Integration verdict. The prescription is the PRUNE
    # mover (mv-only, recoverable backups) — never ``update``: refreshing
    # the generic layer only deepens the masking of the canonical one.
    # The agents-class rows (kind=agents, HIM wave 2026-12-24) appear
    # when a live carrier bundles the agents payload and stamped flat
    # copies sit beside it. Read-only here; the heal itself is
    # operator-invoked.
    from vesma.cli.integration import surface_collisions

    collisions = surface_collisions()
    collision_note = ""
    if collisions:
        listing: list[str] = []
        for c in collisions[:5]:
            names = ", ".join(c.names[:5])
            if len(c.names) > 5:
                names += f" (+{len(c.names) - 5} more)"
            listing.append(
                f"{c.surface} [{c.kind}] vs {c.face} carrier in {c.carrier_home}: {names}"
            )
        more = f" (+{len(collisions) - 5} more surface(s))" if len(collisions) > 5 else ""
        collision_note = (
            " — COLLISION: private carrier layer canonical, generic flat copies shadow it "
            f"(owner doctrine «частное над общим», 2026-12-23): {'; '.join(listing)}{more} "
            "— relocate the generic layer with `vesma integration prune --home <H>` "
            "(move to backup, stamped-only); `vesma integration update` is NOT the "
            "prescription for this class"
        )

    if total_missing > 0:
        return CheckResult(
            "Integration",
            CheckStatus.WARN,
            f"installed v{__version__}, targets: {', '.join(target_notes)}, "
            f"{total_missing} missing file(s) — run `vesma integration setup`"
            + _cap_listing(missing_lines)
            + stale_listings
            + collision_note,
        )
    if total_stale > 0:
        classes: list[str] = []
        if inpack_lines:
            classes.append(
                f"{len(inpack_lines)} in-pack outdated — `vesma integration update` refreshes them"
            )
        if orphan_lines:
            classes.append(
                f"{len(orphan_lines)} orphan (stamped, no longer in the pack) — "
                "`vesma integration update` removes them for the detected targets "
                "it processes (it clears what verify flags)"
            )
        return CheckResult(
            "Integration",
            CheckStatus.WARN,
            f"installed v{__version__}, targets: {', '.join(target_notes)}, "
            + "; ".join(classes)
            + stale_listings
            + collision_note,
        )
    if collisions:
        return CheckResult(
            "Integration",
            CheckStatus.WARN,
            f"installed v{__version__}, targets: {', '.join(target_notes)}, stale: no"
            + collision_note,
        )
    return CheckResult(
        "Integration",
        CheckStatus.PASS,
        f"installed v{__version__}, targets: {', '.join(target_notes)}, stale: no",
    )


#: HIM ``owner_face`` token → the carrier-detector face that detects the
#: channel owning such surfaces (F2 residual fix, bug-pattern b236d930).
#: Freshness for plugin-owned surfaces is judged per OWNING face through
#: this mapping — NEVER by the machine-freshest sighting across all faces
#: (a fresh sibling face must not hide a stale owning face). A token with
#: no mapping here is reported as an honest «unknown» — the doctor never
#: manufactures a stale/verdict from an unmapped name (the F1 lesson).
HIM_OWNER_FACE_CARRIERS: dict[str, str] = {
    "plugin-sync": "zcode-cache",
}


def _check_him_surfaces(
    home: Path | None = None,
    pack_root: Path | None = None,
    matrix_root: Path | None = None,
) -> CheckResult:
    """Read-only «HIM surfaces» attribution — Phase 0 of the HIM contract.

        Archcom 2026-12-18 (decision 585541ec + owner amendments A1/A2):
        attribute every matrix surface present on this machine (path /
        reader_face / owner_face / managed_by), mark dual-face surfaces,
        classify every surface's state (``vendor_state`` vs
        ``artifact_surface``), carry a FRESHNESS column for carrier-owned
        surfaces, and classify vesma's own stale artifacts in-place:

        - ``in-pack outdated`` — stamped, still in the pack: fixable by
          ``vesma integration update`` (the prescription is correct here);
        - ``orphan`` — stamped, no longer in the pack: the honest
          prescription is per-target — ``vesma integration update`` REMOVES
          orphans for the detected targets it processes (verify and orphan
          removal scan the same destinations; live-verified 2026-12-18), so
          the wording names that command and its scope instead of a blanket
          «update will not touch it» (which stopped being true when
          ``update`` learned the orphan-removal leg — present since the
          v6.23.1 tree, tag-verified 2026-12-18);
          surfaces of UNDETECTED targets stay unreachable by update — the
          Phase 2 heal now owns that removal class where the surface is
          healable: ``vesma doctor heal`` (dry-run default) / ``vesma doctor
          heal --apply`` relocates stamped duplicates into timestamped
          backups (mv, never rm; TTL 14 days purged only by explicit
          healer/audit commands, never in the background, live surfaces
          untouched — amendment A4, 2026-12-18); healable surfaces are the
          bounded table in ``vesma.cli.healer.HEALABLE_SURFACES``
          (``~/.agents/skills``, ``~/.copilot/skills``, ``~/.zcode/skills``
          — the host zcode surface joined in Phase 3, slice VESMA-R13) —
          stamped entries on surfaces outside the table stay named as
          out-of-scope warnings;
    (feat(doctor): explicit heal command, per-owning-face HIM freshness (F2), fix hint)
        - ``carrier-owned stale`` — the plugin carrier serving this machine
          is older than this release: reported with the OWNING channel
          command (A1 redirect — report only, never auto-executed).

        Read-only by contract: installer behavior is untouched. A matrix
        with an unsupported schema_version refuses the whole report
        (fail-closed) without degrading anything else; an absent matrix is
        SKIP (not vendored yet — hub pin pending), a corrupt one is WARN.
    """
    try:
        from vesma.cli.integration import (
            NOT_IN_PACK_SOURCE,
            CarrierSighting,
            DeployStatus,
            IntegrationManager,
            _version_sort_key,
            discover_carriers,
            freshness_against,
            known_homes,
            load_targets,
            owning_channel_command,
        )
        from vesma.him import reader as him_reader
    except ImportError as exc:
        return CheckResult("HIM surfaces", CheckStatus.FAIL, f"init failed: {exc}")

    def _him_freshness_note(
        sighting: CarrierSighting | None, release: str, probed_homes: int
    ) -> str:
        """FRESHNESS wording for one plugin-carrier sighting (A1).

        Carrier-owned surfaces are NOT refreshed by ``vesma integration
        update`` — the honest report names the OWNING channel command
        instead (redirect_owner = report + exact command, never auto-exec).
        Machine-level since the Phase 1 cross-home probe (6.23.4): a
        carrier in ANY probed home of this machine (primary + distrobox
        siblings + configured extras) counts; ``probed_homes`` names the
        probe coverage so an operator can see when a carrier could be
        hiding outside it (the documented fallback: run update only from
        the carrier home).
        """
        if sighting is None:
            return (
                "FRESHNESS: n/a — no plugin carrier detected on this machine "
                f"({probed_homes} home(s) probed)"
            )
        version = sighting.carrier.version
        command = owning_channel_command(sighting)
        state = freshness_against(version, release)
        # M-slice E.2: a cross-home redirect row must name its home — the
        # owning channel runs THERE, not wherever doctor happens to execute;
        # and the class distinguishes one carrier per N homes (the live
        # 23.12 machine: zcode-cache in one box, hub faces in another).
        home_note = "" if str(sighting.home) == str(served_home) else f" in {sighting.home}"
        carrier_home_count = len({s.home for s in sightings})
        homes_note = f" (carrier in {carrier_home_count} homes)" if carrier_home_count > 1 else ""
        if state == "fresh":
            return f"FRESHNESS: fresh (carrier v{version}{home_note}{homes_note})"
        if state == "stale":
            return (
                f"FRESHNESS: stale (carrier v{version} < release v{release}{home_note}{homes_note})"
                f" — refresh via the owning channel ({command}); "
                "`vesma integration update` will NOT refresh carrier-owned surfaces"
            )
        # Unknown freshness: an unreadable manifest, or a CROSS-SCHEME
        # version line (the hub marketplace plugin carries its own product
        # line, e.g. 0.6.0, distinct from the CLI 6.x release line — a
        # dotted compare would manufacture a false «stale»). The verdict
        # still fail-closes to redirect_owner (never write beside an
        # unproven carrier) but the report never claims «older than the
        # release» without proof.
        return (
            f"FRESHNESS: unknown — carrier present ({sighting.face} face"
            + (f", v{version}" if version is not None else "")
            + home_note
            + homes_note
            + ", version line not comparable with the release line"
            + f") — refresh via the owning channel ({command}); "
            "`vesma integration update` will NOT refresh carrier-owned surfaces"
        )

    def _plugin_freshness_note(surface: Any, release: str, probed_homes: int) -> str:
        """FRESHNESS judged per OWNING face (F2 residual, b236d930).

        The old code fed the machine-FRESHEST sighting into every
        plugin-owned row — a fresh sibling face hid a stale owning face
        behind it (mixed-face blind spot). Now: the surface's own
        ``owner_face`` tokens map through :data:`HIM_OWNER_FACE_CARRIERS`
        to detector faces; among the owning sightings the LEAST provable
        one wins the row (stale > unknown > fresh — REDIRECT-wins, the
        same precedence as the CLI gate). An owner token without a
        mapping is an honest «unknown» — never a manufactured verdict.
        """
        owner_tokens = tuple(dict.fromkeys(d.owner_face for d in surface.discovery if d.owner_face))
        mapped = [HIM_OWNER_FACE_CARRIERS[t] for t in owner_tokens if t in HIM_OWNER_FACE_CARRIERS]
        unmapped = [t for t in owner_tokens if t not in HIM_OWNER_FACE_CARRIERS]
        if not mapped:
            # EVERY unmapped token is named — an operator must see the
            # full set of faces the mapping does not cover (review fix
            # round 2026-12-18), never just the first.
            names = ", ".join(unmapped) if unmapped else "?"
            verb = "has" if len(unmapped) <= 1 else "have"
            return f"FRESHNESS: unknown — owning face {names} {verb} no carrier-face mapping"
        owning = [s for s in sightings if s.face in set(mapped)]
        if not owning:
            return (
                f"FRESHNESS: n/a — no {'/'.join(sorted(set(mapped)))} carrier detected "
                f"({probed_homes} home(s) probed)"
            )
        stale = [s for s in owning if freshness_against(s.carrier.version, release) == "stale"]
        unknown = [s for s in owning if freshness_against(s.carrier.version, release) == "unknown"]
        if stale:
            worst = min(stale, key=lambda s: _version_sort_key(s.carrier.version or ""))
            note = _him_freshness_note(worst, release, probed_homes)
        elif unknown:
            note = _him_freshness_note(unknown[0], release, probed_homes)
        else:
            best = max(owning, key=lambda s: _version_sort_key(s.carrier.version or ""))
            note = _him_freshness_note(best, release, probed_homes)
        for token in unmapped:
            note += f"; owning face {token} has no carrier-face mapping"
        return note

    served_home = home if home is not None else Path.home()
    if him_reader.resolve_him_matrix(matrix_root) is None:
        return CheckResult(
            "HIM surfaces",
            CheckStatus.SKIP,
            "him matrix not vendored (integrations/him.json) — hub pin pending; "
            "no runtime fetch by design",
        )
    try:
        matrix = him_reader.load_him_matrix(matrix_root)
    except him_reader.HIMError as exc:
        return CheckResult(
            "HIM surfaces",
            CheckStatus.WARN,
            f"him matrix refused (fail-closed): {exc}",
        )

    try:
        mgr = IntegrationManager(version=__version__, pack_root=pack_root, home=served_home)
        cfg = load_targets(home=served_home)
        detected = cfg.detected()
    except Exception as exc:  # doctor reports, doesn't crash
        return CheckResult("HIM surfaces", CheckStatus.FAIL, f"init failed: {exc}")

    # Carrier freshness (machine-level, Phase 1 cross-home probe): every
    # carrier sighting across all known homes of this machine (primary +
    # distrobox siblings + configured extras); plugin-owned surfaces are
    # judged per OWNING face (F2 fix) — never by one machine-wide
    # freshest, which let a fresh sibling face hide a stale owning face.
    sightings = discover_carriers(served_home)
    probed_homes = len(known_homes(served_home))

    # Surface rows: every matrix surface whose path exists in this home.
    # Dual-face marking: the same path declared under more than one
    # distinct reader face (cross-harness) or more than one face pair
    # inside a single surface's discovery.
    path_faces: dict[str, set[str]] = {}
    for harness in matrix.harnesses:
        for surface in harness.surfaces:
            path_faces.setdefault(surface.path, set()).update(surface.faces)
    surface_count = 0
    rows: list[str] = []
    carrier_stale: list[str] = []
    for harness in matrix.harnesses:
        for surface in harness.surfaces:
            if not Path(surface.path).expanduser().exists():
                continue
            surface_count += 1
            faces = surface.faces
            owners = tuple(dict.fromkeys(d.owner_face for d in surface.discovery if d.owner_face))
            row = (
                f"  {surface.kind} {surface.path} — reads:{','.join(faces) or '?'} "
                f"owns:{','.join(owners) or '?'} "
                f"managed_by:{surface.managed_by or 'unattributed'} "
                f"class:{surface.effective_state_class}"
            )
            if surface.mutability:
                row += f" mut:{surface.mutability}"
            if len(path_faces.get(surface.path, ())) > 1 or surface.is_dual_face:
                row += " [dual-face]"
            if surface.managed_by == "plugin":
                note = _plugin_freshness_note(surface, __version__, probed_homes)
                row += " " + note
                if "FRESHNESS: stale" in note:
                    carrier_stale.append(f"{surface.kind} {surface.path} — {note}")
            if surface.effective_state_class == him_reader.VENDOR_STATE:
                row += (
                    " (vendor state — never edit manually; writes belong to "
                    "the owning vendor channel)"
                )
            rows.append(row)

    # Artifact classes: vesma's own deployed artifacts per detected target,
    # classified off the verify engine (read-only reuse, no new write path).
    inpack: list[str] = []
    orphans: list[str] = []
    for target in detected:
        try:
            result = mgr.verify(target.name)
        except Exception as exc:  # one target failing shouldn't abort
            rows.append(f"  {target.name}: verify failed ({exc})")
            continue
        for f in result.files:
            if f.status != DeployStatus.STALE:
                continue
            if f.source == NOT_IN_PACK_SOURCE:
                orphans.append(
                    f"{target.name}: {f.destination} (v{f.deployed_version}) — stamped file "
                    "no longer in the pack: `vesma integration update` removes it for the "
                    "detected targets it processes (it clears what verify flags; "
                    "live-verified 2026-12-18); an UNDETECTED target's duplicate copies on "
                    "the healable surfaces (~/.agents/skills, ~/.copilot/skills, "
                    "~/.zcode/skills) relocate now via `vesma doctor heal --apply` "
                    "(recoverable backups, mv-only)"
                )
            else:
                inpack.append(
                    f"{target.name}: {f.destination} (v{f.deployed_version} < v{__version__}) — "
                    "run `vesma integration update`"
                )

    if surface_count == 0 and not detected:
        return CheckResult(
            "HIM surfaces",
            CheckStatus.PASS,
            f"matrix v{matrix.schema_version}: no surfaces or targets present on this machine",
        )

    head = f"matrix v{matrix.schema_version}, {surface_count} surface(s) attributed"
    classes: list[str] = []
    if inpack:
        classes.append("in-pack outdated")
    if orphans:
        classes.append("orphan")
    if carrier_stale:
        classes.append("carrier-owned stale")
    status = CheckStatus.WARN if classes else CheckStatus.PASS
    if classes:
        detail = head + f" — stale classes: {', '.join(classes)}"
    else:
        detail = head + ", stale classes: none"
    for title, items in (
        ("in-pack outdated", inpack),
        ("orphan", orphans),
        ("carrier-owned stale", carrier_stale),
    ):
        if items:
            detail += f"\n{title} ({len(items)}):\n" + _cap_listing(items)
    if rows:
        detail += "\nsurfaces:\n" + "\n".join(rows)
    if matrix.warnings:
        detail += "\n  matrix warnings: " + "; ".join(matrix.warnings)
    return CheckResult("HIM surfaces", status, detail)


def _check_completion() -> CheckResult:
    """Shell completion installation (custom ``vesma __complete`` engine).

    PASS when the bash script file exists AND ``~/.bashrc`` parses
    (``bash -n``) AND it contains the exact canonical source line AND the
    script binds the primary program name. WARN otherwise, with the precise
    fix hint. bash is the representative shell here (the one whose rc-line
    wiring breaks most often); zsh/fish follow the same installer paths.

    The parse check (wave W-I) exists because a canonical source line is
    worthless when the rc aborts parsing BEFORE reaching it: the
    2026-10-03 field incident — an orphaned ``fi`` left by a half-removed
    legacy completion block — made bash discard every later rc line while
    the line-grep checks below stayed green.
    """
    try:
        from vesma.cli.completion import (
            _canonical_source_line,
            _check_shell_syntax,
            _completion_file_path,
            _parse_failure_line,
            _primary_prog_name,
            _script_version,
        )

        primary = _primary_prog_name()
        script = _completion_file_path("bash")
        if not script.exists():
            return CheckResult(
                "Completion",
                CheckStatus.WARN,
                f"no bash completion script at {script} — run `vesma completion bash`",
            )
        rc = Path.home() / ".bashrc"
        if rc.exists():
            rc_ok, rc_err = _check_shell_syntax("bash", rc)
            if not rc_ok:
                line_no = _parse_failure_line(rc_err)
                where = ""
                if line_no is not None:
                    try:
                        rc_lines = rc.read_text(encoding="utf-8").splitlines()
                    except OSError:
                        rc_lines = []
                    if 1 <= line_no <= len(rc_lines):
                        where = f" at line {line_no}: {rc_lines[line_no - 1].strip()}"
                    else:
                        where = f" at line {line_no}"
                elif rc_err:
                    where = f" ({rc_err.splitlines()[-1]})"
                return CheckResult(
                    "Completion",
                    CheckStatus.WARN,
                    f"{rc} does not parse{where} — completion cannot load even when the "
                    "source line is present; run `vesma completion bash` to repair the "
                    "damaged legacy block",
                )
        canonical = _canonical_source_line("bash")
        try:
            rc_lines = rc.read_text(encoding="utf-8").splitlines() if rc.exists() else []
        except OSError:
            rc_lines = []
        if not any(line.strip() == canonical for line in rc_lines):
            return CheckResult(
                "Completion",
                CheckStatus.WARN,
                f"canonical source line missing from {rc} — run `vesma completion bash`",
            )
        try:
            script_text = script.read_text(encoding="utf-8")
        except OSError:
            script_text = ""
        if f"complete -F _{primary} {primary}" not in script_text:
            return CheckResult(
                "Completion",
                CheckStatus.WARN,
                f"bash script does not bind `{primary}` — run `vesma completion bash`",
            )
        # Staleness (UX-2): every generated script embeds the generating vesma
        # version. A script written by an older vesma — or a pre-stamp install
        # (version None) — keeps working, but may lag new engine behavior (the
        # field case: a stale installed script broke at completion level 2).
        # Every existing script file for every shell is checked; the fix is
        # one command because the installer rewrites the scripts on each run.
        stale: list[str] = []
        for shell_name in ("bash", "zsh", "fish"):
            stale_file = _completion_file_path(shell_name)
            if not stale_file.exists():
                continue
            try:
                installed_version = _script_version(stale_file.read_text(encoding="utf-8"))
            except OSError:
                installed_version = None
            if installed_version != __version__:
                stale.append(
                    f"{shell_name} (installed: {installed_version or 'pre-versioned'}, "
                    f"current: {__version__})"
                )
        if stale:
            return CheckResult(
                "Completion",
                CheckStatus.WARN,
                "stale completion script"
                + ("s" if len(stale) > 1 else "")
                + f": {'; '.join(stale)} — run `vesma completion` to refresh",
            )
        return CheckResult(
            "Completion",
            CheckStatus.PASS,
            f"bash completion installed ({script}, bound: {primary}, vesma {__version__})",
        )
    except Exception as exc:  # doctor reports, doesn't crash
        return CheckResult("Completion", CheckStatus.FAIL, f"check crashed: {exc}")


def _check_pending_refine(settings: Any) -> CheckResult:
    """ADR-0019 Phase D — pending-refinement queue diagnostics.

    Rows with ``pipeline_state='pending'`` are advanced only by the
    BACKGROUND processor (the B2a daemon). The B1 migration backfilled
    bypass-era PUBLISHED rows as pending, so a CLI-only deployment (no
    daemon running) can accumulate a queue that never drains — entries
    stay visible-raw but never refine. This check makes the queue
    visible. Diagnostics ONLY: the doctor deliberately does not run the
    processor — it is a server-side service (``vesma processor start``).
    """
    db_path = settings.db_path
    if not db_path.exists():
        return CheckResult("Pending refine", CheckStatus.PASS, "no database yet")
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE pipeline_state = 'pending'"
            ).fetchone()
            count = int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        if "no such column" in str(exc):
            # Pre-ADR-0019 schema: the pipeline lifecycle column does not
            # exist → no optimistic-publication queue by definition.
            return CheckResult(
                "Pending refine",
                CheckStatus.PASS,
                "pre-ADR-0019 schema (no pipeline lifecycle column)",
            )
        return CheckResult("Pending refine", CheckStatus.FAIL, f"scan error: {exc}")
    except sqlite3.Error as exc:
        return CheckResult("Pending refine", CheckStatus.FAIL, f"scan error: {exc}")
    if count:
        plural = "entry is" if count == 1 else "entries are"
        return CheckResult(
            "Pending refine",
            CheckStatus.WARN,
            f"{count:,} {plural} awaiting async refinement (pipeline_state=pending) "
            "— start the background processor: `vesma processor start` "
            "(CLI-only deployments have no daemon; the queue never drains on its own)",
        )
    return CheckResult("Pending refine", CheckStatus.PASS, "0 entries awaiting refinement")


#: How many non-conformant entry ids the doctor's Tag contract detail
#: enumerates before pointing at the full listing command
#: (cli-audit 2026-10-08 P2: a bare count told the operator nothing).
_TAG_CONTRACT_EXAMPLES = 5


def _check_deletion_journal(settings: Any) -> CheckResult:
    """Stage 1 delete — deletion-journal hash-chain integrity (ArchCom).

    The journal is the tamper-evident record of every tombstone; a broken
    chain means a past deletion was edited or removed outside the API.
    There is no removal path in the product, so a healthy store always
    verifies. The check reuses the store's chain walker over a bare
    connection (no store instantiation → no migration side effects).
    """
    from vesma.storage.sqlite_store import verify_deletion_journal_conn

    db_path = settings.db_path
    if not db_path.exists():
        return CheckResult("Deletion journal", CheckStatus.PASS, "no database yet")
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='deletion_journal'"
            ).fetchone()
            if table is None:
                return CheckResult(
                    "Deletion journal",
                    CheckStatus.PASS,
                    "pre-tombstone schema (no journal table yet)",
                )
            verdict = verify_deletion_journal_conn(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return CheckResult("Deletion journal", CheckStatus.FAIL, f"scan error: {exc}")
    if not verdict["ok"]:
        return CheckResult(
            "Deletion journal",
            CheckStatus.FAIL,
            f"{verdict['reason']} — the deletion record was tampered with "
            f"({verdict['entries']} entries total; verify backups before trusting "
            "the store)",
        )
    # F4 cross-check (cascade review 2026-10-20): every TOMBSTONED row must
    # have its journal entry (the atomic write guarantees it; a miss means
    # a pre-atomic tombstone was never repaired — re-run `vesma delete <id>`
    # to rebuild the entry). The reverse direction is informational only:
    # journal entries whose memory row is gone are legitimately purged
    # predecessors (doc re-ingest replace / restore wipe — Stage 2 will
    # journal those classes).
    unjournaled = 0
    purged = 0
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE workflow_status = 'tombstoned' "
                "AND id NOT IN (SELECT memory_id FROM deletion_journal)"
            ).fetchone()
            unjournaled = int(row[0]) if row else 0
            row = conn.execute(
                "SELECT COUNT(*) FROM deletion_journal "
                "WHERE memory_id NOT IN (SELECT id FROM memories)"
            ).fetchone()
            purged = int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return CheckResult("Deletion journal", CheckStatus.FAIL, f"cross-check error: {exc}")
    entries = verdict["entries"]
    plural = "entry" if entries == 1 else "entries"
    if unjournaled:
        return CheckResult(
            "Deletion journal",
            CheckStatus.FAIL,
            f"{unjournaled} tombstoned row(s) WITHOUT a journal entry — the "
            "deletion record is incomplete (pre-atomic tombstone; re-run "
            "`vesma delete <id>` on the affected memory to rebuild the entry)",
        )
    detail = f"chain intact ({entries:,} {plural})"
    if purged:
        detail += f"; {purged:,} entry(ies) reference purged rows (informational)"
    return CheckResult(
        "Deletion journal",
        CheckStatus.PASS,
        detail,
    )


def _check_tag_contract(settings: Any) -> CheckResult:
    """Report tag contract mode + non-conformant entry count (if fast).

    cli-audit 2026-10-08 (P2): the WARN used to carry only a count ("17
    non-conformant entries") with no way to see WHICH entries — the
    detail now names the first few ids and the command that lists all of
    them. Singular/plural is handled explicitly ("1 entry is" was "1
    entries").
    """
    strict = settings.vesma.strict_tag_contract
    mode = "strict" if strict else "lenient"

    # Count non-conformant entries only if the DB exists and the scan is cheap.
    db_path = settings.db_path
    if not db_path.exists():
        return CheckResult(
            "Tag contract",
            CheckStatus.WARN,
            f"{mode} mode, DB missing — cannot scan",
        )

    non_conformant = 0
    examples: list[str] = []
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            # tags is stored as JSON array; we check for project:/agent:/vesma:
            # prefixes (the legacy mnemos:* spelling counts in the window).
            rows = conn.execute("SELECT id, tags FROM memories").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return CheckResult("Tag contract", CheckStatus.FAIL, f"{mode} mode, scan error: {exc}")

    for raw_id, raw_tags in rows:
        try:
            tags = json.loads(raw_tags) if raw_tags else []
        except (json.JSONDecodeError, TypeError):
            non_conformant += 1
            if len(examples) < _TAG_CONTRACT_EXAMPLES:
                examples.append(str(raw_id))
            continue
        has_project = any(t.startswith("project:") for t in tags)
        has_agent = any(t.startswith("agent:") for t in tags)
        # Subtype tag in either spelling: canonical ``vesma:*`` (6.0+) or
        # legacy ``mnemos:*`` (rows a 5.x build wrote before the 6.0 mover
        # re-slugs them) — both are contract-conformant here.
        has_subtype = any(t.startswith("vesma:") or t.startswith("mnemos:") for t in tags)
        if not (has_project and has_agent and has_subtype):
            non_conformant += 1
            if len(examples) < _TAG_CONTRACT_EXAMPLES:
                examples.append(str(raw_id))

    if non_conformant > 0:
        noun = "entry" if non_conformant == 1 else "entries"
        detail = f"{mode} mode, {non_conformant} non-conformant {noun}"
        if examples:
            shown = ", ".join(f"{e[:8]}…" if len(e) > 8 else e for e in examples)
            more = (
                f" (and {non_conformant - len(examples)} more)"
                if non_conformant > len(examples)
                else ""
            )
            detail += f" — e.g. {shown}{more}"
        detail += " — full list: `vesma tags validate`"
        return CheckResult("Tag contract", CheckStatus.WARN, detail)
    return CheckResult("Tag contract", CheckStatus.PASS, f"{mode} mode, 0 non-conformant entries")


def _copilot_harness_detected() -> bool:
    """Whether the integration registry sees a Copilot harness on this machine.

    Registry-driven (``targets.yaml`` → the ``copilot`` target's detect
    paths — ``~/.copilot/instructions`` / ``~/.copilot/skills``), NOT the
    agents directory itself: a leftover ``~/.copilot/agents`` full of
    unwired agent files on a machine that does not otherwise run Copilot
    must not produce a WARN. When the registry cannot be LOADED the answer
    is ``True`` (don't skip) — the check then keeps its full behavior.
    """
    try:
        from vesma.cli.integration import load_targets

        target = load_targets().get("copilot")
        return target is not None and target.is_detected()
    except Exception as exc:  # doctor reports, doesn't crash
        logger.debug("doctor copilot-harness detection failed: %s", exc)
        return True


def _check_agent_wiring() -> CheckResult:
    """Check Copilot agent MCP wiring status in ``~/.copilot/agents``.

    * SKIP — no agents directory, or no Copilot harness detected by the
      integration registry (the wiring is not applicable on this machine).
    * PASS — all detected agents have vesma tools wired (or are skipped
      via ``tool_profile``).
    * WARN — some agents are unwired (lists the count).
    """
    try:
        from vesma.cli.agent_wiring import DEFAULT_AGENTS_DIR, verify_agents

        if not DEFAULT_AGENTS_DIR.is_dir():
            return CheckResult(
                "Agent wiring",
                CheckStatus.SKIP,
                f"no Copilot agents directory at {DEFAULT_AGENTS_DIR} — not applicable",
            )
        if not _copilot_harness_detected():
            return CheckResult(
                "Agent wiring",
                CheckStatus.SKIP,
                "no Copilot harness detected — agent wiring not applicable "
                f"(agents dir present at {DEFAULT_AGENTS_DIR})",
            )

        summary = verify_agents()
    except Exception as exc:  # doctor reports, doesn't crash
        return CheckResult("Agent wiring", CheckStatus.FAIL, f"check crashed: {exc}")

    if summary.total == 0:
        return CheckResult(
            "Agent wiring",
            CheckStatus.WARN,
            f"no .agent.md files in {DEFAULT_AGENTS_DIR}",
        )

    if summary.unwired == 0 and summary.errors == 0:
        return CheckResult(
            "Agent wiring",
            CheckStatus.PASS,
            f"{summary.wired}/{summary.total} wired, "
            f"{summary.skipped_tool_profile} skipped (tool_profile)",
        )

    return CheckResult(
        "Agent wiring",
        CheckStatus.WARN,
        f"{summary.wired}/{summary.total} wired, {summary.unwired} unwired, "
        f"{summary.skipped_tool_profile} skipped — run `vesma integration setup`",
    )


def _check_plugin_agents() -> CheckResult:
    """Check the plugin-carried agents surface (owner word 2026-12-24).

    The incident class this closes: the harness failed to attach the
    plugin's MCP server and silently DROPPED the pack's plugin-carried
    subagents, while skills stayed visible — invisible until a session
    tried to spawn an agent. Per carrier face the check reports every
    probe class with an honest status:

    * static binding — carrier found, payload ``agents/`` non-empty,
      manifest declares ``agents`` (a missing declaration alone is a nit,
      the bundle proof stays the layout fact);
    * profile resolvability — every payload agent's plugin-form
      ``mcp__plugin_*`` tools reference a server the plugin's OWN
      ``mcp.json`` declares (unresolvable = WARN/P2 with the agent name
      and the missing server);
    * the dynamic injector plane — read-only GET reproducing the
      connector shim's probe logic (the shim itself is NEVER executed);
      ``200/401/403`` = alive, no answer = FAIL — restarting the harness
      session will NOT help, the plane is a service matter;
    * the flat-fallback state — a bundling carrier makes stamped flat
      copies a DUPLICATE (prune class); no bundle makes the flat layer
      REQUIRED (absent = FAIL «MISSING fallback»).

    Heal boundary (honest by contract): this check only NAMES file-leg
    recipes (``integration update`` / ``integration prune``); the plane
    is not healable by this product — the prescription stays «check
    ``vesma service status``, then restart the harness session».
    """
    try:
        from vesma.cli.integration import (
            AgentsSurfaceState,
            PlaneState,
            agents_surface_report,
        )
    except ImportError as exc:
        return CheckResult("Plugin agents", CheckStatus.FAIL, f"init failed: {exc}")

    try:
        reports = agents_surface_report()
    except Exception as exc:  # doctor reports, doesn't crash
        return CheckResult("Plugin agents", CheckStatus.FAIL, f"probe crashed: {exc}")

    if not reports:
        return CheckResult(
            "Plugin agents",
            CheckStatus.SKIP,
            "no vesma plugin-carrier faces on this machine — not applicable",
        )

    rows: list[str] = []
    fails = 0
    warns = 0
    live_rows = 0
    for report in reports:
        fragments: list[str] = [f"agents={report.state.value}"]
        if report.carrier is not None:
            version = report.carrier.version or "?"
            fragments.append(f"carrier=v{version}")
            declares = "yes" if report.declares_agents else "no"
            fragments.append(f"manifest declares agents: {declares}")
        if report.profiles:
            ok = len(report.profiles) - report.unresolvable
            fragments.append(f"profiles={ok}/{len(report.profiles)} resolvable")
            for profile in report.profiles:
                if profile.parse_error:
                    warns += 1
                    fragments.append(f"{profile.name}: frontmatter unreadable")
                for server in profile.missing_servers:
                    warns += 1
                    fragments.append(
                        f"{profile.name}: tool server '{server}' not in the plugin's mcp.json"
                        " — the harness will refuse this agent's spawn"
                    )
                for tool in profile.bare_tools:
                    warns += 1
                    fragments.append(
                        f"{profile.name}: bare tool form '{tool}' — unresolvable under a"
                        " plugin deployment"
                    )
        elif report.state in (AgentsSurfaceState.BUNDLED, AgentsSurfaceState.DUPLICATE):
            fragments.append("profiles=0 payload agents")
        if report.flat_stamped:
            names = ", ".join(report.flat_stamped[:5])
            extra = len(report.flat_stamped) - 5
            more = f" (+{extra} more)" if extra > 0 else ""
            fragments.append(f"flat stamped: {names}{more}")
        if report.plane.state is PlaneState.ALIVE:
            fragments.append(f"plane alive (code={report.plane.code}, {report.plane.latency_ms}ms)")
        elif report.plane.state is PlaneState.UNREACHABLE:
            fails += 1
            code_note = f"code={report.plane.code}" if report.plane.code else "no answer"
            fragments.append(
                f"plane NOT answering ({code_note}, {report.plane.latency_ms}ms)"
                " — restarting the harness session will NOT help; check"
                " `vesma service status` (the injector plane is a service matter,"
                " not a config edit)"
            )
        row = f"{report.face}: " + "; ".join(fragments)
        if report.recipe:
            row += f" — {report.recipe}"
        rows.append(row)
        if report.state in (AgentsSurfaceState.BUNDLED, AgentsSurfaceState.FALLBACK):
            live_rows += 1
        if report.state is AgentsSurfaceState.MISSING:
            fails += 1
        if report.state is AgentsSurfaceState.DUPLICATE:
            warns += 1

    name = "Plugin agents"
    detail = "; ".join(rows)
    if fails:
        return CheckResult(name, CheckStatus.FAIL, detail)
    if warns:
        return CheckResult(name, CheckStatus.WARN, detail)
    if live_rows:
        return CheckResult(name, CheckStatus.PASS, detail)
    return CheckResult(
        name,
        CheckStatus.SKIP,
        detail + " — no agents surface applies on this machine",
    )


# ── Paths overview ────────────────────────────────────────────────────────────


def _collect_paths(settings: Any) -> dict[str, str]:
    """Collect all relevant Vesma paths as display strings.

    Returns a dict with keys: root, config, data_dir, db_path, vault, logs,
    cache, completion, mcp_config.

    cli-audit 2026-10-08 (P1 #10): Root/Config/Cache/Completion used to be
    hardcoded under ``~/.mnemos`` while Data/DB/Vault showed the RESOLVED
    config's paths — with ``VESMA_CONFIG`` active the table mixed two
    worlds. Every row now shows where the ACTUAL writer puts its files:
    Root/Config from the config file ``load_settings`` really loaded,
    Data/DB/Vault/Logs from the resolved settings, and Completion/Cache
    from their real owners — cascade fix 2026-10-09 (P3): completion is
    ALWAYS ``~/.vesma/completion`` (the completion writer takes no config
    override), the cache is the §3.9 XDG cache root; a ``VESMA_CONFIG``
    in a temp dir used to display locations nothing would ever write to.
    """
    home = Path.home()
    from vesma.cli.completion import _completion_dir as completion_dir
    from vesma.config import find_config_file
    from vesma.service.layout import cache_base

    resolved_config = find_config_file()
    root = resolved_config.parent if resolved_config is not None else home / ".vesma"
    mcp_cfg = home / ".config" / "Code" / "User" / "mcp.json"

    # Use ~ abbreviation for display where possible.
    def _display(p: Path) -> str:
        s = str(p)
        home_s = str(home)
        if s.startswith(home_s):
            return "~" + s[len(home_s) :]
        return s

    return {
        "root": _display(root),
        "config": _display(resolved_config) if resolved_config else _display(root / "config.yaml"),
        "data_dir": _display(settings.vesma.data_dir),
        "db_path": _display(settings.db_path),
        "vault": _display(settings.vesma.vault_path),
        "logs": _display(settings.logging.log_file)
        if settings.logging.log_file
        else "(stderr only)",
        "cache": _display(cache_base()),
        "completion": _display(completion_dir()),
        "mcp_config": _display(mcp_cfg),
    }


def _render_paths(paths: dict[str, str]) -> None:
    """Print the paths table to the console."""
    console.print()
    console.print("[bold cyan]── Paths ──────────────────────────────────────[/bold cyan]")
    labels = [
        ("Root", "root"),
        ("Config", "config"),
        ("Data dir", "data_dir"),
        ("DB", "db_path"),
        ("Vault", "vault"),
        ("Logs", "logs"),
        ("Cache", "cache"),
        ("Completion", "completion"),
        ("MCP config", "mcp_config"),
    ]
    for label, key in labels:
        console.print(f"  {label:<13} {paths.get(key, '?')}")
    note = _host_venv_from_box_note()
    if note:
        console.print(f"\n[yellow]⚠[/yellow] {note}")


def _distrobox_context_for_paths() -> tuple[bool, str | None, Path | None]:
    """Box-context seam for the paths note (tests patch this)."""
    from vesma.cli.update_cmd import _distrobox_context

    return _distrobox_context()


def _host_venv_from_box_note() -> str | None:
    """cli-audit 2026-10-08 (P1 #10 / P2 host-binary): explain the "broken"
    host engine venv instead of leaving the operator with a bare
    ModuleNotFoundError.

    Inside a distrobox, ``Path.home()`` is the BOX home, but the engine
    venv layout can resolve to the HOST home (the ``/var/home/<user>``
    prefix); that venv was built for the HOST's CPython — from the box
    (a different interpreter version) its ``bin/vesma`` cannot even boot.
    When that exact mismatch is detectable, say so plainly.
    """
    import sys

    try:
        in_container, _box, host_home = _distrobox_context_for_paths()
    except Exception:  # pragma: no cover — detection is best-effort
        return None
    if not (in_container and host_home):
        return None
    host_venv = host_home / ".local" / "share" / "vesma" / "venv"
    pyvenv_cfg = host_venv / "pyvenv.cfg"
    try:
        if not pyvenv_cfg.is_file():
            return None
        host_version: str | None = None
        for line in pyvenv_cfg.read_text(encoding="utf-8").splitlines():
            if line.startswith("version"):
                host_version = line.split("=", 1)[1].strip()
                break
    except OSError:
        return None
    if not host_version:
        return None
    box_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    if host_version.startswith(box_version):
        return None
    return (
        f"host engine venv {host_venv} was built for CPython {host_version}, "
        f"but this box runs {box_version} — the host-side `vesma` binary is NOT "
        "runnable from inside this box (that is expected, not a broken install): "
        "use this box's own vesma here, and manage the host service from the HOST."
    )


# ── Runner ───────────────────────────────────────────────────────────────────


# Settings-dependent checks (take the resolved settings object).
_SETTINGS_CHECKS = (
    _check_data_dir,
    _check_store_db_files,
    _check_vault,
    _check_sqlite,
    _check_vector_store,
    _check_pending_refine,
    _check_tag_contract,
    _check_deletion_journal,
)


def _run_all_checks() -> list[CheckResult]:
    """Run every check in order, threading the settings object through.

    The doctor must never crash the CLI: each check is wrapped so an
    unexpected exception becomes a FAIL result with the exception message.
    """
    results: list[CheckResult] = []

    # Config first — other checks depend on its resolved settings.
    try:
        result = _check_config()
        settings: Any = result.extra.get("settings")
        results.append(result)
    except Exception as exc:  # doctor must never crash
        results.append(CheckResult("_check_config", CheckStatus.FAIL, f"check crashed: {exc}"))
        settings = None

    # No-arg checks.
    for check in (
        _check_config_skew,
        _check_mcp_server,
        _check_integration,
        _check_him_surfaces,
        _check_completion,
        _check_agent_wiring,
        _check_plugin_agents,
        _check_mcp_transport,
    ):
        try:
            results.append(check())
        except Exception as exc:  # doctor must never crash
            results.append(CheckResult(check.__name__, CheckStatus.FAIL, f"check crashed: {exc}"))

    # Settings-dependent checks.
    for settings_check in _SETTINGS_CHECKS:
        try:
            results.append(settings_check(settings))
        except Exception as exc:  # doctor must never crash
            name = settings_check.__name__
            results.append(CheckResult(name, CheckStatus.FAIL, f"check crashed: {exc}"))

    return results


def _exit_code(results: list[CheckResult]) -> int:
    """Compute the exit code from the check results."""
    if any(r.status == CheckStatus.FAIL for r in results):
        return 1
    if any(r.status == CheckStatus.WARN for r in results):
        return 2
    return 0


def _warn_names(results: list[CheckResult]) -> list[str]:
    """Names of all WARN-level checks in the results."""
    return [r.name for r in results if r.status == CheckStatus.WARN]


# ── Auto-fix actions (--fix) ──────────────────────────────────────────────────


@dataclass
class _FixAction:
    """A callable that attempts to fix a WARN-level check."""

    description: str
    run: Callable[[], tuple[bool, str]]


def _fix_integration_stale() -> tuple[bool, str]:
    """Run ``integration update`` to bring stale files to current version."""
    from vesma.cli.integration import IntegrationManager, load_targets

    mgr = IntegrationManager(version=__version__)
    cfg = load_targets()
    detected = cfg.detected()
    if not detected:
        return False, "no agent harnesses detected"
    updated = 0
    for target in detected:
        mgr.update(target.name)
        # Verify after update — count targets that are now fully current.
        verify = mgr.verify(target.name)
        if verify.stale_count == 0 and verify.missing_count == 0:
            updated += 1
    return True, f"updated {updated}/{len(detected)} target(s) to v{__version__}"


def _fix_agent_wiring() -> tuple[bool, str]:
    """Wire vesma/* into all unwired Copilot agents."""
    from vesma.cli.agent_wiring import detect_agents, wire_agents
    from vesma.cli.util import _resolve_agents_to_wire

    agents = detect_agents()
    if not agents:
        return False, "no agents found"
    to_wire = _resolve_agents_to_wire(agents, select=None, wire_all=True)
    if not to_wire:
        return True, "all agents already wired"
    results = wire_agents(to_wire, mode="wildcard")
    wired = sum(1 for r in results if r.status.value == "wired")
    return True, f"wired {wired}/{len(to_wire)} agent(s)"


def _fix_mcp_registration() -> tuple[bool, str]:
    """Register the MCP server in every registry-declared carrier.

    Single-carrier (owner-ratified 2026-12-08): the legacy ``mcp-setup.sh``
    editor writer is NOT invoked anymore — it would re-create the stale
    editor entry that setup/update remove (the editor surface is upstream-
    deprecated; disabled targets clean it, never write it). Only targets
    that declare their own ``mcp.config`` are registered here.
    """
    from vesma.cli.integration import IntegrationManager

    mgr = IntegrationManager(version=__version__)
    notes: list[str] = []
    any_ok = False
    for target in mgr.targets.detected():
        if target.mcp_config is not None:
            ok, note = mgr.register_mcp(target.name)
            any_ok = any_ok or ok
            notes.append(note)
    if not notes:
        notes.append("no registry-declared MCP carrier detected (single-carrier)")
    return any_ok, "; ".join(notes)


def _fix_action_for(check_name: str) -> _FixAction | None:
    """Return the fix action for a WARN-level check, or None if not fixable."""
    actions: dict[str, _FixAction] = {
        "Integration": _FixAction(
            description="vesma integration update (redeploy stale files)",
            run=_fix_integration_stale,
        ),
        "Agent wiring": _FixAction(
            description="vesma integration setup (wires all agents by default)",
            run=_fix_agent_wiring,
        ),
        "MCP server": _FixAction(
            description="MCP server registration (registry-declared carriers)",
            run=_fix_mcp_registration,
        ),
    }
    return actions.get(check_name)


def _render(results: list[CheckResult]) -> None:
    """Render the results as a rich table."""
    table = Table(title="Vesma Health Check", show_header=True, header_style="bold")
    table.add_column("Status", style="bold", width=4)
    table.add_column("Check", style="bold cyan")
    table.add_column("Detail")

    for r in results:
        if r.status == CheckStatus.PASS:
            icon = "[green]✓[/green]"
        elif r.status == CheckStatus.WARN:
            icon = "[yellow]⚠[/yellow]"
        elif r.status == CheckStatus.SKIP:
            icon = "[dim]○[/dim]"
        else:
            icon = "[red]✗[/red]"
        # S-P3b (security spot-check): the detail is DATA — FS names, paths
        # and report tokens (``[dual-face]``) arrive verbatim, never through
        # the markup parser, which silently DROPS bracketed tokens. The
        # string detail stays canonical for --json consumers (escape lives
        # at the RENDER boundary, not in the strings).
        table.add_row(icon, r.name, Text(r.detail))

    console.print(table)


# ── Command ───────────────────────────────────────────────────────────────────


def _deprecated_flag_hint(old_form: str, new_form: str) -> None:
    """One-line deprecation hint for a hidden legacy flag form (stderr).

    Standing design rule: flags do not replace subcommands. Legacy flag
    forms keep working (scripts may depend on them) but point at the
    canonical subcommand spelling.
    """
    typer.echo(f"[deprecated] `{old_form}` is deprecated — use: {new_form}", err=True)


def _run_paths_overview(*, json_output: bool) -> None:
    """Print the paths overview table and exit 0 (no health checks)."""
    try:
        settings = load_settings()
        settings.resolve_paths()
    except Exception as exc:  # doctor must not crash
        console.print(f"[red]✗[/red] Cannot load settings: {exc}")
        raise typer.Exit(1) from exc
    paths = _collect_paths(settings)
    if json_output:
        console.print_json(json.dumps({"paths": paths}))
    else:
        _render_paths(paths)
    raise typer.Exit(0)


def _print_root_profile_disambiguation() -> None:
    """G2 (ArchCom 2026-10-23): under euid==0, name the roots being diagnosed.

    Doctor never escalates and never switches targets by itself — under
    root it still diagnoses the USER-profile paths AS ROOT RESOLVES THEM
    (root's ``$HOME`` unless the environment overrides it), which is easy
    to misread as "the system profile was checked". One loud line naming
    the resolved config + data root kills the ambiguity. Best-effort on
    both resolutions — a broken config must not hide the line (the
    checks below report the breakage in detail).
    """
    if os.geteuid() != 0:
        return
    from vesma.config import find_config_file

    # The banner is best-effort on both resolutions — the checks below
    # report any breakage in detail.
    try:
        cfg_path = find_config_file()
        cfg_desc = str(cfg_path) if cfg_path else "none found (defaults)"
    except Exception:
        cfg_desc = "unresolved (config check reports the failure)"
    try:
        settings = load_settings()
        settings.resolve_paths()
        data_desc = str(settings.vesma.data_dir)
    except Exception:
        data_desc = "unresolved (config check reports the failure)"
    console.print(
        f"[bold yellow]root shell:[/bold yellow] diagnosing the USER profile as root"
        f" sees it — config: {cfg_desc}, data root: {data_desc}; the SYSTEM profile"
        " (/etc/vesma + /var/lib/vesma) is a separate install — `vesma system"
        " install/uninstall/update` owns it"
    )


def _run_health_checks(*, json_output: bool, fix: bool = False, dry_run: bool = False) -> None:
    """Run every health check, optionally auto-fixing WARN-level results."""
    if not json_output:
        # G2 root disambiguation — first line of the report, never in --json
        # (the JSON payload must stay pure for scripted consumers).
        _print_root_profile_disambiguation()
    results = _run_all_checks()

    # Collect paths from the config check's settings (already loaded).
    settings_obj: Any = None
    for r in results:
        if r.name == "Config":
            settings_obj = r.extra.get("settings")
            break
    paths = _collect_paths(settings_obj) if settings_obj else {}

    fixed: list[str] = []
    fix_skipped: list[str] = []

    if fix:
        if dry_run:
            console.print("\n[cyan][dry-run][/cyan] Preview of auto-fixes:")
        for r in results:
            if r.status != CheckStatus.WARN:
                continue
            action = _fix_action_for(r.name)
            if action is None:
                fix_skipped.append(r.name)
                continue
            if dry_run:
                console.print(f"  [yellow]⚠[/yellow] {r.name} → would run: {action.description}")
                continue
            console.print(f"\n[yellow]⚠[/yellow] {r.name} → fixing...")
            ok, note = action.run()
            if ok:
                console.print(f"  [green]✓[/green] {r.name}: {note}")
                fixed.append(r.name)
            else:
                console.print(f"  [red]✗[/red] {r.name}: {note}")
                fix_skipped.append(r.name)

        if not dry_run and fixed:
            # Re-run the fixed checks to confirm the new status.
            new_results = _run_all_checks()
            results = new_results

        # Orphan/duplicate hint (Phase 2 seam): the generic fix pass never
        # touches the duplicate layer — `fix` has NO hidden coupling with
        # the healer; at most this one line names the explicit command.
        if any(r.status is CheckStatus.WARN and "orphan" in r.detail.lower() for r in results):
            console.print(
                "\n[dim]Duplicate layer detected: use `vesma doctor heal` "
                "(dry-run by default) for recoverable duplicate relocation.[/dim]"
            )

    if json_output:
        exit_code = _exit_code(results)
        payload: dict[str, Any] = {
            "version": __version__,
            "checks": [
                {"name": r.name, "status": r.status.value, "detail": r.detail} for r in results
            ],
            "paths": paths,
            "exit_code": exit_code,
        }
        if fix:
            payload["fixed"] = fixed
            payload["fix_skipped"] = fix_skipped
            payload["dry_run"] = dry_run
        console.print_json(json.dumps(payload))
        raise typer.Exit(exit_code)

    if fix and dry_run:
        # cli-audit 2026-10-08 (P3): the preview used to print the FULL
        # health-check table (plus paths) under the planned-fix list — the
        # operator asked for the fix plan, not another doctor run. The exit
        # code still reflects the current (pre-fix) health.
        code = _exit_code(results)
        console.print()
        console.print(f"[cyan][dry-run][/cyan] Would fix {len(_warn_names(results))} issue(s).")
        raise typer.Exit(code)

    _render(results)
    if paths:
        _render_paths(paths)
    code = _exit_code(results)
    console.print()
    if fix:
        # The fix+dry-run case returned above; here a real fix ran.
        if fixed:
            console.print(f"[green]Fixed: {len(fixed)} issue(s).[/green]")
        if fix_skipped:
            console.print(f"[yellow]Could not auto-fix: {', '.join(fix_skipped)}[/yellow]")
    if code == 0:
        console.print("[green]All checks passed. Vesma is healthy.[/green]")
    elif code == 2:
        console.print("[yellow]⚠ Some checks warn — see above.[/yellow]")
    else:
        console.print("[red]✗ One or more checks failed — see above.[/red]")
    raise typer.Exit(code)


@doctor_app.callback(invoke_without_command=True)
def doctor(
    ctx: typer.Context,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit results as JSON (for scripting / CI) instead of a table.",
        ),
    ] = False,
    fix: Annotated[
        bool,
        typer.Option(
            "--fix",
            help="Deprecated flag form — use: `vesma doctor fix`.",
            hidden=True,
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="With the deprecated --fix flag: preview without executing. "
            "Canonical form: `vesma doctor fix --dry-run`.",
            hidden=True,
        ),
    ] = False,
    paths_only: Annotated[
        bool,
        typer.Option(
            "--paths",
            help="Deprecated flag form — use: `vesma doctor paths`.",
            hidden=True,
        ),
    ] = False,
) -> None:
    """Run Vesma health checks and report status.

    Checks: config, data dir, vault, SQLite DB, vector store, pending
    refinement queue, MCP server, integration layer, agent wiring, tag
    contract, deletion journal (tombstone chain integrity).

    Exit codes: 0 = all pass (or skipped as not applicable), 1 = one or
    more failed, 2 = warnings only.

    Subcommands: `vesma doctor fix` auto-repairs WARN-level checks;
    `vesma doctor paths` prints the paths overview table.
    """
    if ctx.invoked_subcommand is not None:
        # The subcommand (fix/paths) runs its own logic; options placed
        # BEFORE the subcommand word would be silently dropped otherwise.
        if json_output or fix or dry_run or paths_only:
            typer.echo(
                "note: options placed before the subcommand are ignored — "
                "pass them after it (e.g. `vesma doctor fix --json`)",
                err=True,
            )
        return
    # ── No subcommand: legacy flag forms, then the default check run ────
    if paths_only:
        _deprecated_flag_hint("vesma doctor --paths", "vesma doctor paths")
        _run_paths_overview(json_output=json_output)
    if fix:
        _deprecated_flag_hint("vesma doctor --fix", "vesma doctor fix")
        _run_health_checks(json_output=json_output, fix=True, dry_run=dry_run)
    _run_health_checks(json_output=json_output)


@doctor_app.command(name="fix")
def doctor_fix(
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Preview what would be fixed without executing.",
        ),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit results as JSON (for scripting / CI) instead of a table.",
        ),
    ] = False,
) -> None:
    """Auto-fix WARN-level checks (stale integration, unwired agents, MCP registration).

    Attempts to repair WARN-level checks: stale integration →
    `integration update`, unwired agents → `vesma integration setup`,
    missing MCP → MCP registration. FAIL-level checks are not
    auto-fixable. After fixes, re-runs the affected checks and reports
    the new status. With `--dry-run`: previews what would be fixed
    without executing.
    """
    _run_health_checks(json_output=json_output, fix=True, dry_run=dry_run)


def _serialize_plan(plan: Any) -> dict[str, Any]:
    """Machine-readable projection of a HealPlan (for ``heal --json``)."""
    return {
        "matrix_schema_version": plan.matrix_schema_version,
        "surfaces": [
            {
                "surface": surface.declared,
                "carrier_present": surface.carrier_present,
                "entries": [entry.source.as_posix() for entry in surface.entries],
                "skipped": list(surface.skipped),
            }
            for surface in plan.surfaces
        ],
        "purges": [
            {"path": str(purge.path), "age_days": purge.age_days, "proof": purge.proof}
            for purge in plan.purges
        ],
        "refusals": list(plan.refusals),
        "hollow_carriers": list(plan.hollow_carriers),
        "out_of_scope": list(plan.out_of_scope),
        "kept_foreign": list(plan.kept_foreign),
    }


def _serialize_outcome(outcome: Any) -> dict[str, Any]:
    """Machine-readable projection of a HealOutcome (for ``heal --json``)."""
    return {
        "moved": [[str(src), str(dest)] for src, dest in outcome.moved],
        "purged": [str(path) for path in outcome.purged],
        "skipped_rows": list(outcome.skipped_rows),
        "verify_legs": dict(outcome.verify_legs),
        "rolled_back": outcome.rolled_back,
        "defect": outcome.defect,
        "un_restored": [[str(src), str(dest)] for src, dest in outcome.un_restored],
        "journal": str(outcome.journal_path) if outcome.journal_path else None,
        "manifest": str(outcome.manifest_path) if outcome.manifest_path else None,
        "restart_note": outcome.restart_note,
    }


def _run_heal(*, apply: bool, json_output: bool, home: Path | None) -> None:
    """Run the Phase 2 healer (dry-run preview by default) and render it."""
    try:
        from vesma.cli.healer import RESTART_NOTE, Healer, HealerRefusedError
        from vesma.him import reader as him_reader
    except ImportError as exc:
        console.print(f"[red]✗ heal unavailable: {exc}[/red]")
        raise typer.Exit(1) from exc

    served_home = home if home is not None else Path.home()
    healer = Healer(served_home, version=__version__)
    try:
        plan = healer.plan()
    except him_reader.HIMError as exc:
        if json_output:
            console.print_json(
                json.dumps(
                    {
                        "mode": "apply" if apply else "dry-run",
                        "error": str(exc),
                        "exit_code": 1,
                    }
                )
            )
        else:
            console.print(f"[red]✗ heal refused (fail-closed): {exc}[/red]")
        raise typer.Exit(1) from exc

    # Matrix provenance (review fix round 2026-12-18, defence in depth):
    # a matrix resolved through the loader's CWD/ancestor fallback rungs
    # is safe to READ but never safe to MUTATE by.
    provenance_ok = healer.matrix_provenance() is not None
    try:
        outcome = healer.apply(plan) if apply else None
    except HealerRefusedError as exc:
        if json_output:
            console.print_json(
                json.dumps(
                    {
                        "mode": "apply",
                        "error": str(exc),
                        "exit_code": 1,
                    }
                )
            )
        else:
            console.print(f"[red]✗ heal refused (mutation gate): {exc}[/red]")
        raise typer.Exit(1) from exc
    defect = (outcome.defect is not None or bool(outcome.un_restored)) if outcome else False
    # Exit semantics (review fix round): "0 = clean" must not lie to
    # scripts — an apply with honest skip rows (TOCTOU vanished, rename
    # refused, TTL purge failed) is a WARNING run (2), never 0. R13: a
    # hollow owning carrier (detected WITHOUT a skills payload) refuses
    # the surfaces it owns at PLAN time — the loud, distinct exit 3
    # (matching the live-gate redirect's «carrier action required»
    # vocabulary): repair the carrier via the named owning-channel
    # command and re-run; precedence over 1/2 because the carrier repair
    # dominates the post-run action list.
    warnings = bool(plan.out_of_scope) or bool(outcome and outcome.skipped_rows)
    if plan.hollow_carriers:
        exit_code = 3
    elif plan.refusals or defect:
        exit_code = 1
    else:
        exit_code = 2 if warnings else 0

    if json_output:
        console.print_json(
            json.dumps(
                {
                    "mode": "apply" if apply else "dry-run",
                    "plan": _serialize_plan(plan),
                    "outcome": _serialize_outcome(outcome) if outcome else None,
                    "exit_code": exit_code,
                }
            )
        )
        raise typer.Exit(exit_code)

    prefix = "[cyan][dry-run][/cyan] " if not apply else ""
    verb = "Would heal" if not apply else "Healed"
    console.print(f"{prefix}[bold]vesma doctor heal[/bold] — matrix v{plan.matrix_schema_version}")
    if not provenance_ok:
        console.print(
            "  [yellow]⚠ matrix provenance unproven (resolved through the CWD/ancestor "
            "loader rungs) — dry-run only; --apply refuses to mutate[/yellow]"
        )
    for surface in plan.surfaces:
        # Only healable-table surfaces reach the plan (out-of-table ones
        # are named in the out-of-scope rows below) — so this state line
        # can no longer lie about the CLI being the owner of a surface
        # the table does not cover (review fix round); R13 adds the
        # hollow state (owning carrier detected without a payload — the
        # surface is refused, see the hollow rows below).
        if surface.carrier_hollow:
            state = "owning carrier detected WITHOUT a skills payload — heal refused (see below)"
        elif surface.carrier_present:
            state = "owning carrier present"
        else:
            state = "no owning carrier — the CLI layer IS the owner (nothing is a duplicate)"
        console.print(f"  surface {surface.declared}: {state}")
        for entry in surface.entries:
            if outcome is not None:
                moved = [dest for src, dest in outcome.moved if src == entry.source]
                dest = moved[0].as_posix() if moved else "(skipped — see below)"
            else:
                dest = f"<home>/.local/share/vesma/backups/skills-prune-<UTC>/{entry.dest_name}"
            console.print(f"    {entry.source.as_posix()} [dim]→[/dim] {dest}")
        if surface.skipped:
            console.print(f"    [dim]kept (not provably ours): {', '.join(surface.skipped)}[/dim]")
    for row in plan.refusals:
        console.print(f"  [red]✗ refusal: {row}[/red]")
    for row in plan.hollow_carriers:
        console.print(f"  [red]✗ hollow carrier: {row}[/red]")
    for row in plan.out_of_scope:
        console.print(f"  [yellow]⚠ out of scope: {row}[/yellow]")
    for purge in plan.purges:
        action = "would purge" if not apply else "purged"
        console.print(
            f"  [yellow]TTL {action}: {purge.path.name} "
            f"(age {purge.age_days}d, {purge.proof})[/yellow]"
        )
    for row in plan.kept_foreign:
        console.print(f"  [dim]kept: {row}[/dim]")
    if outcome is not None:
        for row in outcome.skipped_rows:
            console.print(f"  [yellow]⚠ {row}[/yellow]")
        for name, report in outcome.verify_legs.items():
            style = "green" if report.startswith("OK") else "red"
            console.print(f"  verify {name}: [{style}]{report}[/{style}]")
        if outcome.rolled_back:
            console.print(f"[red]✗ DEFECT: {outcome.defect}[/red]")
            for missed_src, missed_dest in outcome.un_restored:
                console.print(
                    f"  [red]✗ NOT RESTORED: {missed_dest} → {missed_src} — "
                    "manual recovery required[/red]"
                )
        elif outcome.moved:
            console.print(
                f"[green]✓ {verb} {len(outcome.moved)} duplicate(s); verify green.[/green]"
            )
        if outcome.purged:
            console.print(
                f"[green]✓ TTL purged {len(outcome.purged)} expired backup dir(s).[/green]"
            )
    else:
        moved_total = sum(len(surface.entries) for surface in plan.surfaces)
        if moved_total:
            console.print(
                f"{prefix}{verb} {moved_total} duplicate(s) — re-run with [bold]--apply[/bold]."
            )
        elif plan.hollow_carriers:
            console.print(
                f"{prefix}Nothing to heal — hollow owning carrier(s) refuse the surfaces "
                "they own (repair first, see above)."
            )
        else:
            console.print(
                f"{prefix}Nothing to heal — no stamped duplicates under an owning carrier."
            )
    console.print(f"[dim]{RESTART_NOTE}[/dim]")
    if exit_code == 1:
        console.print("[red]✗ heal finished with refusals/defects — see above.[/red]")
    elif exit_code == 2:
        console.print(
            "[yellow]⚠ warnings only — out-of-scope stamped entries left untouched.[/yellow]"
        )
    elif exit_code == 3:
        console.print(
            "[red]✗ hollow owning carrier — repair it (owning-channel command above) "
            "and re-run the heal.[/red]"
        )
    raise typer.Exit(exit_code)


@doctor_app.command(name="heal")
def doctor_heal(
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help="Execute the heal (moves + TTL purge + verify). Default is a "
            "dry-run preview: nothing moves, nothing is deleted.",
        ),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit the plan/outcome as JSON (for scripting / CI).",
        ),
    ] = False,
    home: Annotated[
        Path | None,
        typer.Option(
            "--home",
            help="Heal an alternate home directory (cross-environment installs, "
            "e.g. another container's home). Matrix ~ paths resolve against it.",
        ),
    ] = None,
) -> None:
    """Preview the heal plan (dry-run by default); pass --apply to execute.

    Phase 2 duplicate healer (archcom 2026-12-18 contract v1.1, amendments
    A2/A4): relocates OUR stamped ``vesma-*`` duplicates off the healable
    skill surfaces (``~/.agents/skills``, ``~/.copilot/skills``,
    ``~/.zcode/skills``) into a timestamped backup directory under
    ``~/.local/share/vesma/backups/``
    — 100% move, 0 deletion, 0 edits of foreign content, ``mcp.json`` and
    every vendor_state surface untouchable by design — then runs the
    composite verifier (stamp inventory + MCP smoke probe + carrier
    presence); any red leg rolls the batch back automatically. Expired
    backup directories are purged on a 14-day TTL (A4) — explicit
    command runs only, dry-run never deletes.

    Exit codes: 0 = healed / clean / nothing to heal, with NO skips;
    1 = refusals, verify defect or rolled-back batch; 2 = warnings only —
    stamped entries on surfaces the bounded healable table does not cover
    yet, OR an apply run with honest skip rows (an entry that vanished /
    re-stamped between plan and apply, a rename the OS refused, a TTL
    purge that failed — «0» must never lie to a script about a run that
    did not fully complete); 3 = a hollow owning carrier (an owning-face
    carrier detected WITHOUT a skills payload) refuses the surfaces it
    owns at PLAN time — repair it via the owning-channel command named in
    the report (e.g. ``plugin-sync install`` for the zcode cache) and
    re-run; precedence over 1/2. An unproven matrix provenance refuses
    the mutation with 1. The «verify after restart» note always applies.
    """
    _run_heal(apply=apply, json_output=json_output, home=home)


@doctor_app.command(name="paths")
def doctor_paths(
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit the paths object as JSON (for scripting / CI).",
        ),
    ] = False,
) -> None:
    """Show the paths overview table (config, data dir, DB, vault, …).

    Prints only the paths quick reference — where every artifact lives —
    without running any health checks. `--json` emits the same object for
    scripting; always exits 0.
    """
    _run_paths_overview(json_output=json_output)


# ── service installation checks (layout v1 §3.10, DR-01…DR-13) ───────────────


def _render_service_findings(results: list[Any]) -> None:
    """Render DR findings as a rich table (status / id / check / detail+fix)."""
    table = Table(
        title="Service Installation Check (DR-01…DR-13)",
        show_header=True,
        header_style="bold",
    )
    table.add_column("Status", style="bold", width=4)
    table.add_column("ID", style="bold cyan", width=6)
    table.add_column("Check")
    table.add_column("Detail")

    for f in results:
        if f.severity.value == "OK":
            icon = "[green]✓[/green]"
        elif f.severity.value == "WARN":
            icon = "[yellow]⚠[/yellow]"
        else:
            icon = "[red]✗[/red]"
        # Same render-boundary discipline as the checks table (S-P3b):
        # detail/fix are literal data; only the ``fix:`` label is styling.
        detail = Text(f.detail)
        if f.fix_command:
            detail.append("\n").append("fix: ", style="bold").append(f.fix_command)
        table.add_row(icon, f.check_id, f.title, detail)
    console.print(table)


@doctor_app.command(name="service")
def doctor_service(
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit findings as JSON (for scripting / CI).",
        ),
    ] = False,
) -> None:
    """Check the service installation (layout v1 §3.10, DR-01…DR-13).

    READ-ONLY by contract: findings carry severity OK/WARN/FAIL and a
    ready fix command, but the doctor never executes fixes itself.
    Exit codes: 0 = all OK, 1 = one or more FAIL, 2 = warnings only.
    """
    from vesma.service import doctor_checks
    from vesma.service.errors import ManifestError

    try:
        findings = doctor_checks.run_service_checks()
    except ManifestError as exc:  # fail-closed installation load
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(1) from exc

    if json_output:
        code = doctor_checks.exit_code(findings)
        console.print_json(
            json.dumps(
                {
                    "version": __version__,
                    "checks": [
                        {
                            "check_id": f.check_id,
                            "title": f.title,
                            "severity": f.severity.value,
                            "detail": f.detail,
                            "fix_command": f.fix_command,
                        }
                        for f in findings
                    ],
                    "exit_code": code,
                }
            )
        )
        raise typer.Exit(code)

    _render_service_findings(findings)
    code = doctor_checks.exit_code(findings)
    console.print()
    if code == 0:
        console.print("[green]Service installation is healthy.[/green]")
    elif code == 2:
        console.print("[yellow]⚠ Some checks warn — see above.[/yellow]")
    else:
        console.print("[red]✗ One or more checks failed — see above.[/red]")
    raise typer.Exit(code)


if __name__ == "__main__":  # pragma: no cover — manual invocation
    doctor_app()
