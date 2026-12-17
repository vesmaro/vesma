"""Shared test setup and fixtures for the Vesma test suite.

MCP stub
--------
We inject minimal stubs into
``sys.modules`` here - before any test file imports ``vesma.mcp_server`` -
so that the dispatch / routing tests can run without the real SDK.

The stubs replicate the MCP SDK 2.x contract (#185): ``Server`` registers
handlers via constructor kwargs (``on_list_tools`` / ``on_call_tool``) and
the wire types are plain attribute holders.

If the real ``mcp`` package is installed (a core dependency since 4.1.0)
the guard ``if "mcp" not in sys.modules`` ensures the stubs are skipped and
the real implementation is used instead.

Rate-limiter reset
------------------
The ``reset_rate_limiter`` autouse fixture clears the in-process slowapi
storage before every test so one test's calls do not bleed into the next
test's quota (all TestClient requests share ``host="testclient"``).

Import pin (#288)
-----------------
``src/`` of THIS checkout is front-pinned on ``sys.path`` before any
``vesma`` import, with a fail-loud provenance assert on
``vesma.__file__``. A version-skew shadow-import (user-site editable
install / ``.venv`` / another checkout on ``PYTHONPATH``) once silently
pointed the suite at a stale build and produced 7 phantom sweeper
failures — the pin makes that impossible to miss instead.

Store-home isolation (wave 61 test-isolation slice)
----------------------------------------------------
The ``isolated_store_home`` autouse fixture flips ``HOME`` into ``tmp_path``
and strips path-bearing env vars (``VESMA_CONFIG``, store-path overrides,
XDG roots), so no test resolves the invoking user's live ``~/.vesma`` —
neither the config-search read nor call-time ``Path.home()`` writers such
as the sync/scanner audit logs. Guard: ``tests/test_store_isolation_guard.py``.

Console env profile (CI-only help-test failures, 2026-10-20)
--------------------------------------------------------------
CI runners export color-forcing variables (``FORCE_COLOR``,
``CLICOLOR_FORCE``, ``GITHUB_ACTIONS``, …) that rich/typer/click honor even
under CliRunner's pipe capture: typer BAKES ``FORCE_TERMINAL=True`` at
``typer.rich_utils`` import time, and rich injects ANSI spans mid-string
("Tip: add \\x1b[1;32m-h\\x1b[0m …", option names split as
"-\\x1b[0m\\x1b[1;2;36m-check"), so plain substring assertions stop
matching. The profile below strips those variables for the WHOLE pytest
process BEFORE any vesma/typer import — per-invocation ``env=`` pins cannot
undo import-time baking, so the process level is the only reliable seam.
Under a clean shell this is a no-op (every locally-green test renders
byte-identically); under CI it makes console output identical to local.
Guard: ``tests/test_console_env_profile_guard.py``.

Real-store net-effect guard (chore/test-isolation)
----------------------------------------------------
The per-test checks above pin the isolation MECHANISM; this layer pins the
suite-wide NET effect. At session start — before the first test, while
HOME / XDG_* still point at the real environment — the session-scoped
``real_user_store_baseline`` fixture lstats the real user store
(``~/.vesma`` plus ``$XDG_DATA_HOME``/vesma). The companion guard
(``tests/test_user_store_guard.py``) is sunk to the very end of the
session by ``pytest_collection_modifyitems`` and re-scans: any created,
deleted, or modified path there fails the suite — meaning the test
process (or something it spawned) reached the production user store
despite the per-test fixture. On a machine where unrelated live
processes write to the store mid-run the guard names the changed paths
so the operator can attribute them; on a clean CI runner it is
deterministic.
"""

from __future__ import annotations

import os
import sys

#: Color-forcing variables deleted for the whole pytest run (see profile
#: docstring). ``NO_COLOR`` is set as defense-in-depth for any consumer that
#: checks it directly (rich's own ``no_color`` detection). Deliberately does
#: NOT touch ``COLUMNS``/``TERM``: none of the observed failures involve
#: wrapping, and pinning width would change rendering for every test.
_COLOR_FORCING_VARS: tuple[str, ...] = (
    "FORCE_COLOR",
    "CLICOLOR_FORCE",
    "PY_COLORS",
    "GITHUB_ACTIONS",
    "TTY_COMPATIBLE",
)

for _var in _COLOR_FORCING_VARS:
    os.environ.pop(_var, None)
os.environ.setdefault("NO_COLOR", "1")
del _var

# Imports deliberately AFTER the env surgery: the profile must be applied
# before any import that could bake console state (same seam as the
# `import vesma` noqa below).
from collections.abc import Callable, Iterator  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

import pytest  # noqa: E402

from tests._user_store_guard import (  # noqa: E402
    USER_STORE_GUARD_TEST,
    snapshot_roots,
    store_roots,
)

# ---------------------------------------------------------------------------
# Import pin (#288) — the suite MUST import THIS checkout's vesma
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"

# Unconditional front-pin: whichever interpreter/environment runs pytest,
# `import vesma` hits <checkout>/src first — ahead of any shadow install
# (user-site editable, .venv, another checkout on PYTHONPATH). Note: this
# pin does not itself cover the gitignored gRPC stubs in
# federation/gen/python/ — those are loaded by src/vesma/_mesh_gen.py
# via a path resolved from its own __file__, so pinning the package
# transitively pins the generated stubs to the same checkout as well.
# A hook-based __editable__ install (MetaPathFinder) intercepts imports
# before sys.path is consulted — the pin cannot win there; the provenance
# assert below is what converts that skew into a loud collection-time
# failure instead of phantom test results.
sys.path.insert(0, str(SRC_ROOT))

import vesma  # noqa: E402  — deliberately AFTER the sys.path pin

_resolved = Path(vesma.__file__).resolve()
_expected = (SRC_ROOT / "vesma" / "__init__.py").resolve()
assert _resolved == _expected, (
    "vesma imported from the wrong checkout: "
    f"{_resolved} — the test suite MUST run against {SRC_ROOT}. "
    "A shadow install (user-site editable / .venv / another checkout) "
    "shadow-imports a stale build and produces phantom failures (#288)."
)
del _resolved, _expected

# ---------------------------------------------------------------------------
# Minimal MCP stubs - only installed when mcp is not already present
# ---------------------------------------------------------------------------

if "mcp" not in sys.modules:

    class _Server:
        """Stub replicating the MCP SDK 2.x Server constructor contract.

        Handlers are registered via the ``on_list_tools`` / ``on_call_tool``
        constructor kwargs (the 1.x runtime decorators were removed in
        SDK 2.0 — see #185). The stub keeps the same attribute surface the
        ported ``vesma.mcp_server`` module relies on.
        """

        def __init__(
            self,
            name: str,
            *,
            version: str = "",
            on_list_tools=None,
            on_call_tool=None,
            **_kwargs,
        ) -> None:
            self.name = name
            self.version = version
            self.on_list_tools = on_list_tools
            self.on_call_tool = on_call_tool

        def create_initialization_options(self):
            return {}

    class _TextContent:
        """Stub for mcp.types.TextContent - supports attribute access on .text."""

        def __init__(self, *, type: str, text: str) -> None:
            self.type = type
            self.text = text

    class _Tool:
        """Stub for mcp.types.Tool - preserves name/description/input_schema.

        The SDK 2.x attribute is ``input_schema`` (the wire alias
        ``inputSchema`` is serialization-only). The stub mirrors that.
        """

        def __init__(
            self,
            *,
            name: str,
            description: str | None = None,
            input_schema: dict,  # canonical 2.x name (alias: inputSchema)
        ) -> None:
            self.name = name
            self.description = description
            self.input_schema = input_schema

    class _ListToolsResult:
        """Stub for mcp.types.ListToolsResult."""

        def __init__(self, *, tools: list) -> None:
            self.tools = tools

    class _CallToolResult:
        """Stub for mcp.types.CallToolResult.

        N1 (W4 final slice) — the naming TRUTH: the real SDK's PYTHON
        attribute is ``is_error`` (snake_case); ``isError`` exists only
        as the to-camel ALIAS on the WIRE (``model_dump(by_alias=True)``
        → ``"isError"`` — the MCP protocol spelling). Production
        constructs with ``is_error=`` — do NOT "fix" that call site to
        ``isError=``, the alias is what puts isError on the wire. This
        stub accepts BOTH spellings (tests may build the wire form
        directly) and exposes ``is_error`` as the attribute."""

        def __init__(
            self,
            *,
            content: list,
            is_error: bool = False,
            isError: bool = False,  # noqa: N803 - the WIRE-key spelling
        ) -> None:
            self.content = content
            self.is_error = is_error or isError
            self.isError = self.is_error  # the wire-key alias, tests only

    class _CallToolRequestParams:
        """Stub for mcp.types.CallToolRequestParams."""

        def __init__(self, *, name: str, arguments: dict | None = None) -> None:
            self.name = name
            self.arguments = arguments

    class _PaginatedRequestParams:
        """Stub for mcp.types.PaginatedRequestParams."""

        def __init__(self, *, cursor: str | None = None) -> None:
            self.cursor = cursor

    _mcp_stub = MagicMock()

    _mcp_server_stub = MagicMock()
    _mcp_server_stub.Server = _Server

    _mcp_stdio_stub = MagicMock()

    _mcp_types_stub = MagicMock()
    _mcp_types_stub.TextContent = _TextContent
    _mcp_types_stub.Tool = _Tool
    _mcp_types_stub.ListToolsResult = _ListToolsResult
    _mcp_types_stub.CallToolResult = _CallToolResult
    _mcp_types_stub.CallToolRequestParams = _CallToolRequestParams
    _mcp_types_stub.PaginatedRequestParams = _PaginatedRequestParams

    sys.modules.update(
        {
            "mcp": _mcp_stub,
            "mcp.server": _mcp_server_stub,
            "mcp.server.stdio": _mcp_stdio_stub,
            "mcp.types": _mcp_types_stub,
        }
    )


@pytest.fixture(autouse=True)
def reset_rate_limiter() -> None:
    """Reset the in-process rate-limiter storage before every test.

    The slowapi ``Limiter`` is a module-level singleton keyed by client host.
    Starlette's ``TestClient`` always presents ``host="testclient"``, so
    all test requests share the same bucket.  Resetting between tests
    prevents one test's calls from bleeding into the next test's quota.
    """
    from vesma.api.rate_limit import limiter

    limiter._storage.reset()
    yield


@pytest.fixture(autouse=True)
def no_update_check_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the update-check kill switch for the whole suite (issue #445).

    The check is default-ON in product and rides ``MemoryManager.stats()`` —
    without this guard every stats()-calling test would attempt a PyPI fetch
    (fresh tmp data_dir = cache miss, 3s timeout offline). The suite is
    offline by contract; tests that exercise the check itself re-enable it
    locally (``monkeypatch.delenv``) or inject a fetcher.
    """
    monkeypatch.setenv("VESMA_UPDATES_CHECK", "off")
    yield


@pytest.fixture(autouse=True)
def no_mcp_http_leg_in_shared_env(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Disable the lifespan's MCP HTTP leg in the shared suite (ADR-0050 W1).

    The conftest MCP-SDK stubs above mean some tests import
    ``vesma.mcp_server`` with the stub ``_Server``; that module object can
    survive in the package namespace into LATER tests, and the real
    ``StreamableHTTPSessionManager.run()`` then calls ``stub.lifespan`` —
    AttributeError on every REST test whose lifespan starts with
    ``mcp.endpoint_enabled=True`` (the CI break of the f2210af merge).
    The shared environment therefore refuses the leg at its single choke
    point; the endpoint contract tests opt IN through their module-scoped
    real-SDK fixture, which owns the stub/real module identity for its
    own lifetime.
    """
    if request.module.__name__ == "tests.test_mcp_http_endpoint":
        yield
        return
    from typing import Any

    import vesma.api.main as api_main

    def _refuse() -> Any:
        raise ImportError(
            "MCP HTTP leg is disabled in the shared test environment "
            "(ADR-0050 W1); opt in via tests/test_mcp_http_endpoint.py"
        )

    monkeypatch.setattr(api_main, "build_mcp_session_manager", _refuse)
    yield


# ---------------------------------------------------------------------------
# Store-home isolation (wave 61 test-isolation slice)
# ---------------------------------------------------------------------------

#: Path-bearing environment variables the suite must never inherit from the
#: invoking shell. On an operator machine ``VESMA_CONFIG`` points at the LIVE
#: store config (``~/.vesma/config.yaml``), and the two canonical + two alias
#: variables (issue #139) override store paths directly. Deliberately a fixed
#: list, NOT a ``VESMA_*`` wildcard: the kill-switch set by
#: ``no_update_check_network`` must survive regardless of fixture ordering.
_PATH_ENV_VARS: tuple[str, ...] = (
    "VESMA_CONFIG",
    "VESMA_VESMA__DATA_DIR",
    "VESMA_VESMA__VAULT_PATH",
    "VESMA_DATA_DIR",
    "VESMA_VAULT__VAULT_PATH",
    # XDG roots: unset (not redirected) means the product defaults resolve
    # under HOME — which this fixture flips — so default-path-resolution
    # tests stay self-consistent. Same shape as test_service_doctor's
    # local ``isolated_home`` fixture.
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
)


@pytest.fixture(autouse=True)
def reset_mcp_dispatch_global_state() -> Iterator[None]:
    """Reset the mcp_server dispatch-wrapper globals between tests (QA-4).

    Two module globals survive tests and leak into dispatch rendering:
    ``_checkpoint_tracker`` (the ⚠️ checkpoint reminder arms after 12
    calls or 900s since the last wrapper save — a full-suite run arms it
    via earlier wrapper-driving tests, and before the cascade D3-6
    suffix exemption it appended to EVERY normal-return body,
    breaking exact-equality asserts by suite ORDER, not by defect;
    the fixture stays load-bearing for the NON-refusal exact-equality
    pins and for tests that assert the reminder itself) and
    ``_server_update_state`` (the once-per-process upgrade-notice flag).
    Both are reset here so body rendering is a function of the test, not
    of suite ordering or wall clock. Cascade A2-2/K2-5: the reset goes
    through the product seam and FAILS LOUD on shape drift — a silent
    no-op here would resurrect the order flake it exists to kill.
    """
    import vesma.mcp_server as ms

    tracker = getattr(ms, "_checkpoint_tracker", None)
    if not isinstance(tracker, dict) or "calls_since_save" not in tracker:
        raise AssertionError(
            "vesma.mcp_server._checkpoint_tracker drifted from the dict "
            "shape the reset fixture depends on — update the fixture"
        )
    tracker["calls_since_save"] = 0
    tracker["last_save_ts"] = 0.0
    reset_update_state = getattr(ms, "_reset_server_update_state", None)
    if not callable(reset_update_state):
        raise AssertionError(
            "vesma.mcp_server._reset_server_update_state vanished — the "
            "reset fixture depends on this product seam"
        )
    reset_update_state()
    yield


@pytest.fixture(autouse=True)
def isolated_store_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """Isolate EVERY test from the invoking user's real store home.

    Call-time ``Path.home()`` resolution is everywhere in the product
    (``vesma.audit.sync_audit_path``, ``vesma.cli.doctor``,
    ``vesma.cli.completion``, ``vesma.cli.update_cmd``,
    ``vesma.store_migration``, ``vesma.config.find_config_file`` — plus the
    ``~`` expansion of every config path), so a test that never touches a
    store surface can still READ the live config — and audit-writing
    surfaces WRITE the live store. Observed live (2026-10-10): a solo run
    of ``tests/test_b2b_semantics.py`` appended a ``sync-import`` line to
    the REAL ``~/.vesma/logs/sync-audit.jsonl`` via
    ``vesma.audit.log_sync_audit`` (wave-61 test-isolation card).

    This autouse fixture flips ``HOME`` to a per-test fake home next to
    ``tmp_path`` and strips the path-bearing env vars listed in
    ``_PATH_ENV_VARS``, so ``find_config_file()`` falls through to "no user
    config" and every default resolves under the fake home. Tests that
    isolate further (their own ``HOME``/``VESMA_CONFIG``/``Path.home``
    patching — the established idiom in test_cli, test_home_flip,
    test_zero_config, test_doctor_*, test_service_*) compose cleanly:
    monkeypatch restores LIFO. Tests that exercise import-time path
    constants (``vesma.cli.agent_wiring.DEFAULT_AGENTS_DIR``,
    ``vesma.updates.FALLBACK_UPDATE_DIR``, ``vesma.cli.main`` ai-brain
    defaults) already redirect those explicitly; those constants predate
    any fixture and cannot be re-pointed from here.

    ``tests/test_store_isolation_guard.py`` fails loudly if this guarantee
    regresses.

    Placement: the fake home is a SIBLING of ``tmp_path``
    (``<tmp_path>-home``), not a child. Some suites assert on the FULL
    content of ``tmp_path`` (report-only contracts:
    ``test_doctor_mcp_check.py::test_check_is_report_only`` requires
    ``list(tmp_path.iterdir()) == []``), so the fixture must not add
    entries there; the pytest tmp-world parent dir owns the cleanup.
    """
    home = tmp_path.parent / f"{tmp_path.name}-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in _PATH_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    yield home


@pytest.fixture(autouse=True)
def no_host_port_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Installer port gates must never depend on the HOST's live ports.

    ADR-0058 Now-P0a gave ``install``/``install_system`` a live-occupancy
    preflight of the inventory ports (api / mesh.tcp / mcp.front). On a
    machine where vesma itself (or any other service) already listens on
    a canon port, the REAL probe would refuse every installer test — the
    same host-dependence class the ``no_host_systemctl`` fixtures kill
    for the systemd bus. The autouse stub no-ops the probe for the whole
    suite; the port-gate pins (tests/test_service_port_inventory.py)
    re-arm the real implementation (yielded below) or inject a refusing
    fake through this same seam for their duration.
    """
    from vesma.service import port_inventory

    real = port_inventory.preflight_inventory
    monkeypatch.setattr(port_inventory, "preflight_inventory", lambda surfaces, **_: None)
    yield real


@pytest.fixture(autouse=True)
def no_claim_judge_probes(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., object]]:
    """The claim judge (ADR-0058 §3, fix wave) is part of the installer
    port gate: ``install``/``install_system`` run ``find_conflicts`` over
    the inventory, and the judge PROBES the recorded claims' ports live —
    on a box where vesma itself listens on a canon port, the real judge
    would refuse installer tests exactly like the preflight stub above.
    The autouse stub answers «no recorded conflicts»; port-gate pins
    re-arm the real judge (yielded below) or inject a faking one through
    this same seam for their duration.
    """
    from vesma.service import instance_registry

    real = instance_registry.find_conflicts
    monkeypatch.setattr(instance_registry, "find_conflicts", lambda ports, **_: [])
    yield real


@pytest.fixture(autouse=True)
def isolate_root_logger():
    """Restore the root logger around every test (full-suite isolation leak).

    ``vesma``'s CLI commands (``serve`` / ``fetch`` / ``meta-poll`` /
    ``mcp-server``) call :func:`vesma.logging_setup.setup_logging`, which
    clears the root handlers and installs a console ``StreamHandler`` bound
    to the ``sys.stderr`` captured for THAT test. pytest closes the capture
    when the test ends, but the handler stays on the root logger — every
    later test that emits a log record then gets an
    "--- Logging error --- … ValueError: I/O operation on closed file"
    traceback printed into its own captured output, breaking CLI-JSON
    assertions (``vesma doctor`` subcommands, service doctor) in
    full-suite runs while staying green solo.

    Snapshot-and-restore of handlers + level per test keeps every test's
    logging view pristine regardless of which CLI commands earlier tests
    ran in-process.
    """
    import logging

    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    yield
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


@pytest.fixture(scope="session", autouse=True)
def real_user_store_baseline() -> tuple[list[Path], dict[str, tuple[int, int]]]:
    """Snapshot the real user store before the first test runs.

    Session-scoped autouse so the capture happens at session start — at
    that point HOME / XDG_* still point at the real environment (the
    per-test ``isolated_store_home`` fixture is function-scoped and has
    not run yet). The guard test (sunk to the end of the session by the
    hook below) diffs this snapshot against the store's post-suite state;
    see ``tests/test_user_store_guard.py``.
    """
    roots = store_roots()
    return roots, snapshot_roots(roots)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Sink the user-store guard to the very end of the session.

    The guard compares the real store against its session-start baseline,
    so it is only meaningful once every other test has finished.
    """
    guards = [item for item in items if item.name == USER_STORE_GUARD_TEST]
    if guards:
        rest = [item for item in items if item.name != USER_STORE_GUARD_TEST]
        items[:] = rest + guards


# ── CodeMode wave 1: pinned runtime discovery (task:codemode) ────────────────
#
# The sandbox e2e tests (parity, §C battery) need the PINNED deno binary
# (sha256-verified before use — the §4.1 pin discipline). It is NOT in the
# wheel (spec §4.1): tests look at VESMA_CODEMODE_DENO_PATH, then the
# worktree scratch .scratch/codemode/deno/deno. Absent → the e2e tests
# SKIP with an explicit reason; unit tests never needed it.


@pytest.fixture(scope="session")
def codemode_runtime() -> Path:
    """Locate + sha256-verify the pinned sandbox runtime (skip if absent)."""
    import os

    from vesma.codemode_sandbox import DENO_298_SHA256, SandboxUnavailableError, verify_runtime

    env_path = os.environ.get("VESMA_CODEMODE_DENO_PATH")
    candidates = [Path(env_path)] if env_path else []
    candidates.append(Path(__file__).resolve().parent.parent / ".scratch/codemode/deno/deno")
    for candidate in candidates:
        try:
            verify_runtime(candidate, DENO_298_SHA256)
        except SandboxUnavailableError:
            continue
        return candidate
    pytest.skip(
        "codemode runtime unavailable: pinned deno 2.9.8 not found "
        "(set VESMA_CODEMODE_DENO_PATH or place the binary at "
        ".scratch/codemode/deno/deno)"
    )


@pytest.fixture(scope="session")
def codemode_bwrap() -> str:
    """The bwrap path (skip the OS-layer battery legs if absent)."""
    from vesma.codemode_sandbox import find_bwrap

    bwrap = find_bwrap()
    if bwrap is None:
        pytest.skip("bwrap unavailable — the OS-layer sandbox cannot start")
    return bwrap
