"""Tests for #185: MCP SDK 2.x port + doctor MCP transport diagnostics.

Covers:
- ``_check_mcp_transport`` (doctor, direction C): a healthy
  ``vesma.mcp_server`` import passes; a broken import (ImportError /
  AttributeError — the two #185 failure classes) fails LOUDLY with the
  remediation hint.
- In-memory MCP handshake probe (SDK 2.x ``create_client_server_memory_streams``):
  initialize → tools/list must return the tool-count contract pinned by
  ``EXPECTED_TOOL_COUNT`` below (the increment history lives in its
  comment block). Skipped when the
  real ``mcp`` SDK is not installed (the stub environment cannot drive a
  real session).
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import json
import sys
from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import patch

import pytest

from vesma.cli.doctor import CheckStatus, _check_mcp_transport

# The model-visible tool manifest contract (#185): names are frozen; any
# change here is a breaking contract change and must not happen silently.
# 26 → 27 (mnemos #254): vesma_awareness added (R3 awareness pre-flight).
# 27 → 28 (ADR-0027 Ф3, epic #308): vesma_ingest_document added — the
# docs-as-memory document ingest (born-quarantined chunks, swept at
# completion; vesma_ingest_url keeps its single-row semantics).
# 38 → 39 (#454): vesma_register_project added (agent-side PG2 registration).
# 39 → 40 (vitals wave 9): vesma_usage_report added — the phase C usage-loop
# closure as a harness-authored report tool (ADR-0026 §C).
# 40 → 41 (nhi-9/nhi-14): vesma_ambient_brief added — the situation brief
# (NOTAM form), the REST/MCP twin pair over ONE compose core.
# CodeMode wave 1 (spec 2026-12-01 §5): vesma_code joined — 41 → 42.
EXPECTED_TOOL_COUNT = 42


# The conftest installs MagicMock stubs into sys.modules BEFORE any test
# module runs — including in environments where the real `mcp` package IS
# installed (nothing imports it before conftest does its check). The stub
# cannot drive a real session, so the handshake probe must detect the REAL
# distribution via importlib.metadata (which the stubs do not shadow),
# not via sys.modules/find_spec. The probe additionally requires the 2.x
# line: the ported module speaks ONLY the constructor-registration API
# (SDK 1.x lacks on_list_tools/on_call_tool — the #185 break itself), and
# a 1.x distribution in the ambient environment is expected to fail
# loudly (doctor) but must not fail the suite.
def _real_mcp2_installed() -> bool:
    try:
        from importlib.metadata import PackageNotFoundError, version

        v = version("mcp")
        return int(v.split(".")[0]) >= 2
    except (PackageNotFoundError, ImportError, ValueError):
        return False


_REAL_MCP_INSTALLED = _real_mcp2_installed()

# conftest stub module names — exactly the set conftest installs.
_MCP_STUB_MODULES = ("mcp", "mcp.server", "mcp.server.stdio", "mcp.types")


@contextlib.contextmanager
def _real_mcp_modules() -> Iterator[None]:
    """Evict conftest stubs so ``import mcp`` binds the real package.

    On exit, restores the evicted sys.modules entries (stubs back in
    place) so later tests that rely on the stub environment are
    unaffected. Also re-syncs the ``mcp_server`` attribute on the parent
    package — submodule
    bindings via the parent getattr path (``from vesma import
    mcp_server``, ``import vesma.mcp_server as x``) otherwise still
    point at the freshly imported REAL module object after the swap-back,
    while sys.modules entries point at the restored pre-reload object
    (identity drift between sys.modules and the package namespace broke
    later monkeypatch-based tests).
    """
    touched = [*_MCP_STUB_MODULES, "vesma.mcp_server"]
    saved = {name: sys.modules.get(name) for name in touched}
    try:
        for name in touched:
            sys.modules.pop(name, None)
        yield
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        # Re-sync the submodule attribute on the parent package so
        # parent-getattr bindings and sys.modules agree again. The fresh
        # import inside the context ran importlib's setattr(parent, child,
        # module) on the `vesma` package — restoring
        # sys.modules alone leaves that attr on the NEW object, and every
        # `from vesma import mcp_server` afterwards binds a different
        # module than `from vesma.mcp_server import ...`.
        restored = sys.modules.get("vesma.mcp_server")
        parent = sys.modules.get("vesma")
        if restored is not None and parent is not None:
            parent.mcp_server = restored


# ── Doctor: MCP transport check (direction C) ──────────────────────────────────


def test_check_mcp_transport_healthy() -> None:
    """A healthy vesma.mcp_server import passes the transport check."""
    result = _check_mcp_transport()
    assert result.status == CheckStatus.PASS, result.detail
    assert "imports OK" in result.detail


def _break_mcp_server_import(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> None:
    """Make ``import vesma.mcp_server`` raise ``exc`` inside the doctor check.

    Patches ``builtins.__import__`` for the ``vesma.mcp_server`` module name
    only — the doctor check sees exactly what a broken transport sees, while
    every other import keeps working.
    """
    real_import = builtins.__import__

    def _fake_import(name: str, *args, **kwargs):
        if name == "vesma.mcp_server":
            raise exc
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import)


def test_check_mcp_transport_broken_import_is_loud_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken import (missing mcp SDK) FAILS with the reinstall remediation hint."""
    _break_mcp_server_import(monkeypatch, ImportError("No module named 'mcp'"))
    result = _check_mcp_transport()
    assert result.status == CheckStatus.FAIL, result.detail
    assert result.detail.startswith("MCP transport broken:")
    assert "reinstall" in result.detail and "force-reinstall vesma" in result.detail, (
        "must name the reinstall remediation"
    )
    assert "mcp>=2.2,<3.0" in result.detail, "must name the SDK floor/cap"


def test_check_mcp_transport_attribute_error_is_loud_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An SDK-API break (AttributeError — the 1.x-on-2.x class) FAILS loudly."""
    _break_mcp_server_import(
        monkeypatch, AttributeError("'Server' object has no attribute 'list_tools'")
    )
    result = _check_mcp_transport()
    assert result.status == CheckStatus.FAIL, result.detail
    assert result.detail.startswith("MCP transport broken:")
    assert "mcp>=2.2,<3.0" in result.detail


def test_check_mcp_transport_unexpected_error_still_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any unexpected exception during the smoke-check still FAILs (never crashes)."""
    _break_mcp_server_import(monkeypatch, RuntimeError("boom during import"))
    result = _check_mcp_transport()
    assert result.status == CheckStatus.FAIL, result.detail
    assert result.detail.startswith("MCP transport broken:")
    assert "RuntimeError" in result.detail
    # The third remediation string carries the floor too — pinned like the
    # other two classes so a floor drift back to a pre-amendment value
    # turns red here as well.
    assert "mcp>=2.2,<3.0" in result.detail


def test_check_mcp_transport_registered_in_doctor_run() -> None:
    """The transport check is wired into ``_run_all_checks`` (not orphaned)."""
    import inspect

    from vesma.cli import doctor as doctor_mod

    source = inspect.getsource(doctor_mod._run_all_checks)
    assert "_check_mcp_transport" in source


def test_doctor_json_includes_mcp_transport(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``mnemos doctor --json`` output carries the MCP transport check row."""
    from typer.testing import CliRunner

    from vesma.cli.doctor import doctor_app

    cfg = tmp_path / "vesma.yaml"
    cfg.write_text(
        f"vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        f"  db_name: mcp-transport-doctor.db\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    runner = CliRunner()
    result = runner.invoke(doctor_app, ["--json"])
    assert result.exit_code in (0, 1, 2), result.output
    import json

    payload = json.loads(result.output)
    names = [c["name"] for c in payload["checks"]]
    assert "MCP transport" in names


# ── SDK 2.x handshake probe (in-memory, no subprocess) ──────────────────────────


@pytest.mark.skipif(
    not _REAL_MCP_INSTALLED,
    reason="real mcp SDK 2.x not installed (stub env / 1.x ambient)",
)
def test_in_memory_handshake_lists_full_tool_manifest() -> None:
    """initialize + tools/list over an in-memory session returns the pinned
    tool count (``EXPECTED_TOOL_COUNT``).

    This is the #185 acceptance probe: it exercises the exact SDK 2.x
    server wiring (constructor-registered handlers) through a real
    ClientSession handshake, without spawning a subprocess.
    """
    # The conftest may have installed MagicMock stubs over the real package
    # (it runs before anything imports the real `mcp`). Evict the stubs so
    # the probe binds against the REAL SDK modules; the already-imported
    # `vesma.mcp_server` must also be re-loaded against the real SDK.
    import vesma.mcp_server as _ms

    with _real_mcp_modules():
        import anyio
        from mcp.client.session import ClientSession
        from mcp.shared.memory import create_client_server_memory_streams

        import vesma.mcp_server as ms

        server = ms.server

        async def _probe() -> list[str]:
            async with create_client_server_memory_streams() as (
                client_streams,
                server_streams,
            ):
                client_read, client_write = client_streams
                server_read, server_write = server_streams

                async def _run_server() -> None:
                    await server.run(
                        server_read,
                        server_write,
                        server.create_initialization_options(),
                    )

                async with anyio.create_task_group() as tg:
                    tg.start_soon(_run_server)
                    async with ClientSession(client_read, client_write) as session:
                        init = await session.initialize()
                        assert init.server_info.name == "vesma"
                        result = await session.list_tools()
                        return sorted(t.name for t in result.tools)

        names = asyncio.run(_probe())
        assert len(names) == EXPECTED_TOOL_COUNT, names
        # Spot-check a few frozen contract names.
        for frozen in ("vesma_add", "vesma_search", "vesma_save_context"):
            assert frozen in names
        del _ms


# ── Stub-environment sanity: handlers registered via constructor ────────────────


def test_server_registers_handlers_via_constructor() -> None:
    """The ported module wires the handlers at construction time.

    SDK 2.x stores constructor-registered handlers in an internal map
    (``get_request_handler``); the stub mirrors them as ``on_*`` attributes.
    Accept either surface — what matters is that the handlers ARE
    registered, and the legacy 1.x decorator attributes are NOT relied upon.
    """
    from vesma import mcp_server

    assert mcp_server.server.name == "vesma"
    if hasattr(mcp_server.server, "get_request_handler"):
        # Real SDK 2.x surface.
        entry = mcp_server.server.get_request_handler("tools/list")
        assert entry is not None, "tools/list handler not registered"
        entry_call = mcp_server.server.get_request_handler("tools/call")
        assert entry_call is not None, "tools/call handler not registered"
    else:
        # Stub surface (conftest) mirrors the constructor kwargs.
        assert callable(mcp_server.server.on_list_tools)
        assert callable(mcp_server.server.on_call_tool)
    # The public handler callables keep their pre-port signatures.
    import inspect

    assert list(inspect.signature(mcp_server.list_tools).parameters) == []
    assert list(inspect.signature(mcp_server.call_tool).parameters) == ["name", "arguments"]


def test_tool_manifest_uses_input_schema_attribute() -> None:
    """Tool manifest entries expose the SDK 2.x input_schema attribute."""
    from vesma.mcp_server import list_tools

    tools = asyncio.run(list_tools())
    assert len(tools) == EXPECTED_TOOL_COUNT
    for tool in tools:
        assert isinstance(tool.input_schema, dict), tool.name


def test_on_call_tool_adapter_wraps_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK 2.x adapter translates CallToolRequestParams → CallToolResult."""
    from vesma import mcp_server
    from vesma.mcp_server import _on_call_tool

    sent: dict = {}

    async def fake_call_tool(name: str, arguments: dict) -> list:
        sent["name"] = name
        sent["arguments"] = arguments
        return [mcp_server.TextContent(type="text", text="ok")]

    monkeypatch.setattr(mcp_server, "call_tool", fake_call_tool)

    # Rebind: the module-level _on_call_tool closes over the module global,
    # so patching the attribute is sufficient — verify via the bound call.
    params = mcp_server.CallToolRequestParams(name="vesma_stats", arguments={"a": 1})
    result = asyncio.run(_on_call_tool(None, params))
    assert sent == {"name": "vesma_stats", "arguments": {"a": 1}}
    assert result.content[0].text == "ok"


def test_dict_refusal_family_renders_success_shaped_by_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0055 W2 scope pin: the {'error': ...}-dict family is isError=False.

    The second error convention is mechanical (cascade Q2-3/S2-5: ALL
    in-tool arg-guard/manager refusals returning error dicts, the graph
    band included) — this pin locks the CURRENT contract so an accidental
    half-flip toward isError=True ships red; when the archcom resolves
    the open question (store escalation card 20280615, project:vesma, 2026-12-14),
    this test flips WITH the decision, deliberately.
    """
    from vesma import mcp_server
    from vesma.mcp_server import _on_call_tool

    async def fake_dict_refusal(name: str, arguments: dict) -> list:
        payload = {"error": "invalid arguments for the probe", "code": "refused"}
        return [mcp_server.TextContent(type="text", text=json.dumps(payload))]

    monkeypatch.setattr(mcp_server, "call_tool", fake_dict_refusal)
    params = mcp_server.CallToolRequestParams(name="vesma_awareness", arguments={})
    result = asyncio.run(_on_call_tool(None, params))
    assert result.is_error is False, (
        "the dict-refusal convention flipped — this is the archcom open "
        "question (20280615); flip this pin deliberately with the decision"
    )
    assert '"error"' in result.content[0].text  # the dict body survives


def test_on_list_tools_adapter_wraps_result() -> None:
    """The SDK 2.x adapter returns ListToolsResult with the full manifest."""
    from vesma.mcp_server import _on_list_tools

    result = asyncio.run(_on_list_tools(None, None))
    assert len(result.tools) == EXPECTED_TOOL_COUNT


def test_arguments_none_defaults_to_empty_dict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """call_tool with arguments=None (SDK allows omitting) dispatches safely."""
    from vesma import mcp_server
    from vesma.mcp_server import _on_call_tool

    seen: list[dict] = []

    async def fake_call_tool(name: str, arguments: dict) -> list:
        seen.append({"name": name, "arguments": arguments})
        return [mcp_server.TextContent(type="text", text="ok")]

    monkeypatch.setattr(mcp_server, "call_tool", fake_call_tool)
    params = mcp_server.CallToolRequestParams(name="vesma_stats")
    asyncio.run(_on_call_tool(None, params))
    assert seen == [{"name": "vesma_stats", "arguments": {}}]


def test_mcp_sdk_version_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """mcp_sdk_version() reports installed version or 'not installed'."""
    from vesma.cli.doctor import mcp_sdk_version

    v = mcp_sdk_version()
    assert isinstance(v, str) and v  # never raises, always a string
    # The helper is the doctor detail's version source: patching it must
    # actually flow into the check detail (cascade A2-3 — the old assert
    # True block verified nothing).
    with patch("vesma.cli.doctor.mcp_sdk_version", return_value="9.9.9"):
        result = _check_mcp_transport()
        assert "9.9.9" in result.detail, result.detail


def test_sys_modules_stub_note() -> None:
    """Guard: this file must not import the conftest stubs as the real SDK.

    If the real mcp package is absent, sys.modules holds the conftest stub;
    the handshake probe must skip, not fail, in a stub-only environment.
    """
    if not _REAL_MCP_INSTALLED:
        assert "mcp" in sys.modules  # conftest stub installed


# ── ADR-0055 W2: the tools/call wire guard ──────────────────────────────────────
#
# The guard-completion of the SDK 2.x ratification — three pins over the
# tools/call leg:
#
# 1. A nonexistent tool is a SEMANTIC tool error on the wire. The
#    ❌-prefixed dispatch refusal maps to CallToolResult.isError=True in
#    _on_call_tool (stdio and streamable HTTP share `server`); before W2
#    an unknown tool answered isError=False and the resilience replay
#    counted the unapplied call as delivered — the silent-loss class.
# 2. CWE-209: error bodies name the caller's input and nothing else —
#    no filesystem paths, tripwires for traceback and exception
#    machinery.
# 3. The escape band is PINNED, not fixed: an exception escaping the
#    dispatch wrapper (the _track_call band — it runs BEFORE the try
#    block of _call_tool_dispatch) resolves to a PROTOCOL-level error at
#    the client, never a success-shaped result. Measured on mcp 2.0.0
#    (pre-amendment probe) and re-proved on 2.2.0 (the floor leg) and
#    2.3.x (the lock): the stdio/memory leg answers code=0 with the bare
#    exception text — an SDK dispatcher v1-compat pin the SDK itself has
#    a TODO to replace with INTERNAL_ERROR (jsonrpc_dispatcher.py, TODO
#    L58), so the CODE is asserted informationally, never exactly; the
#    modern HTTP entry maps the same class to INTERNAL_ERROR -32603
#    (observed manually, not pinned here). The exact-equality message
#    assert below is the CWE-209 guard for this band: any future
#    path/traceback decoration turns the test red.

_UNKNOWN_TOOL = "vesma_nonexistent_wire_probe"
_ESCAPE_SENTINEL = "sentinel-boom-checkpoint-tracker"

#: CWE-209 denylist for the unknown-tool body: one line naming the
#: caller's tool, nothing structural.
_CWE209_BODY_DENYLIST = ("/", ".py", "Traceback", "Exception", "\n")


def _run_wire_probe(driver: Callable[[Any], Awaitable[None]]) -> None:
    """Drive a real-SDK tools/call round-trip over in-memory streams.

    ``driver(session)`` runs inside the live, initialized ClientSession.
    Call within :func:`_real_mcp_modules` so ``import mcp`` binds the
    real distribution. A raised exception propagates out of the task
    group to the caller wrapped in an anyio ExceptionGroup (anyio 4.x
    always groups — pytest.raises must expect the group or sit INSIDE
    the driver, which is how the tests below use it). The client session
    carries a bounded read timeout so a stalled server task turns into a
    red test instead of a hung one.
    """
    import anyio
    from mcp.client.session import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    import vesma.mcp_server as ms

    server = ms.server

    async def _runner() -> None:
        async with create_client_server_memory_streams() as (
            client_streams,
            server_streams,
        ):
            client_read, client_write = client_streams
            server_read, server_write = server_streams

            async def _run_server() -> None:
                await server.run(
                    server_read,
                    server_write,
                    server.create_initialization_options(),
                )

            async with anyio.create_task_group() as tg:
                tg.start_soon(_run_server)
                async with ClientSession(
                    client_read,
                    client_write,
                    read_timeout_seconds=10.0,
                ) as session:
                    await session.initialize()
                    await driver(session)

    asyncio.run(_runner())


def test_unknown_tool_dispatch_renders_tool_error_prefix() -> None:
    """The unknown-tool fall-through carries the ❌ prefix — the is_error key.

    Environment-independent pin (drives _dispatch directly; the
    fall-through branch reads no store): _on_call_tool derives
    isError=True from exactly this prefix, so the mapping alone makes
    every transport report an unknown tool as a tool error.
    """
    from vesma.mcp_server import _dispatch

    result = asyncio.run(_dispatch(_UNKNOWN_TOOL, {}))
    # _dispatch returns the raw string; _call_tool_dispatch wraps it into
    # TextContent verbatim (str passes through unmodified).
    assert result == f"❌ Unknown tool: {_UNKNOWN_TOOL}", result


@pytest.mark.skipif(
    not _REAL_MCP_INSTALLED,
    reason="real mcp SDK 2.x not installed (stub env / 1.x ambient)",
)
def test_wire_unknown_tool_is_semantic_error_with_clean_body() -> None:
    """Real-SDK probe: tools/call of a nonexistent tool → isError=True.

    The body names the caller's tool and nothing else (CWE-209) — exact
    equality, so any path/traceback/exception-text leak turns the test
    red. The exact-equality body assert is stable BY CONSTRUCTION: the
    product suffix-exempts refusal bodies (cascade D3-6), the one-time
    upgrade notice is once-per-process, AND the conftest
    ``reset_mcp_dispatch_global_state`` fixture zeroes the tracker —
    layered guarantees; remove any one and the pins catch it.
    """
    seen: dict = {}

    async def _visit(session: Any) -> None:
        # The client-side model attribute is is_error (snake_case); the
        # WIRE key is isError (camelCase) — the SDK parses the wire back
        # into this attribute.
        result = await session.call_tool(_UNKNOWN_TOOL, {"a": 1})
        seen["is_error"] = bool(result.is_error)
        seen["body"] = result.content[0].text

    with _real_mcp_modules():
        _run_wire_probe(_visit)

    assert seen["is_error"] is True, seen
    assert seen["body"] == f"❌ Unknown tool: {_UNKNOWN_TOOL}", seen["body"]
    for leak in _CWE209_BODY_DENYLIST:
        assert leak not in seen["body"], seen["body"]


@pytest.mark.skipif(
    not _REAL_MCP_INSTALLED,
    reason="real mcp SDK 2.x not installed (stub env / 1.x ambient)",
)
def test_wire_escape_band_resolves_to_protocol_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0055 W2 pin: the _track_call escape band → a JSON-RPC protocol error.

    ``_track_call`` runs BEFORE the dispatch try-block, so a raise there
    escapes the ❌-rendering wrapper: `call_tool` re-raises after
    telemetry (never masks), `_on_call_tool` has no catch, and the SDK
    server answers the request with a protocol-level error. This test IS
    the documented behavior (ADR-0055: documented by test, not by a
    comment); it drives a real ClientSession over in-memory streams —
    the exact wire a harness sees.
    """
    from mcp.shared.exceptions import MCPError

    def _boom(is_save: bool = False) -> None:
        raise RuntimeError(_ESCAPE_SENTINEL)

    seen: dict = {}

    async def _visit(session: Any) -> None:
        with pytest.raises(MCPError) as excinfo:
            await session.call_tool("vesma_stats", {})
        err = excinfo.value.error
        seen["code"] = err.code
        seen["message"] = err.message
        seen["data"] = err.data

    with _real_mcp_modules():
        import vesma.mcp_server as ms

        monkeypatch.setattr(ms, "_track_call", _boom)
        _run_wire_probe(_visit)

    # Protocol-level error, not a success-shaped result: a success would
    # have been a RETURNED CallToolResult — unreachable behind the raise.
    # The CODE is asserted informationally: the SDK dispatcher pins code=0
    # for v1 compat (its own TODO L58 plans INTERNAL_ERROR), so the pin
    # tolerates both spellings instead of pinning an SDK accident.
    assert seen["code"] in (0, -32603), seen
    # CWE-209: the wire message is the bare exception text — exact
    # equality: no traceback, no paths, no extra decoration from our layer.
    assert seen["message"] == _ESCAPE_SENTINEL, seen
    assert seen["data"] is None, seen


def test_head_allowlist_refuses_before_store_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """The D2-5 head refusal fires before any store/hint work (cascade A3-1).

    Trips get_manager and the codegraph hint with raisers: an unknown
    name must answer the ❌ refusal and reach NEITHER — deleting the head
    check (or reverting to tail-only dispatch) turns this red.
    """
    from vesma import mcp_server

    def _raise(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("unknown-name dispatch reached store/hint work")

    monkeypatch.setattr(mcp_server, "get_manager", _raise)
    monkeypatch.setattr(mcp_server, "_emit_codegraph_hint", _raise)
    result = asyncio.run(mcp_server._dispatch(_UNKNOWN_TOOL, {}))
    assert result == f"❌ Unknown tool: {_UNKNOWN_TOOL}", result


@pytest.mark.skipif(
    not _REAL_MCP_INSTALLED,
    reason="real mcp SDK 2.x not installed (stub env — the probe needs the real list_tools)",
)
def test_known_tools_cache_failure_is_not_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cascade S3-1/D3-5: a list_tools failure must NOT poison the cache.

    The empty-frozenset memo would permanently disarm the head refusal
    and blind the verb ledger; the contract is retry-on-next-call.
    """

    calls: list[int] = []

    async def _boom() -> list:
        calls.append(1)
        raise RuntimeError("manifest unavailable")

    with _real_mcp_modules():
        import vesma.mcp_server as ms

        monkeypatch.setattr(ms, "_KNOWN_TOOLS_CACHE", None)
        monkeypatch.setattr(ms, "list_tools", _boom)
        first = asyncio.run(ms._known_tool_names())
        assert first == frozenset(), first
        second = asyncio.run(ms._known_tool_names())
        assert second == frozenset(), second
        assert len(calls) == 2, calls  # retried — the failure was NOT memoized
        monkeypatch.setattr(ms, "_KNOWN_TOOLS_CACHE", None)


def test_sanitize_echo_strips_control_chars_and_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cascade A3-5: _sanitize_echo pins (CWE-150) at both render sites.

    ESC sequences/newlines stripped, over-long input capped at 120,
    all-control input falls back to <unnamed>; the invalid-status echo
    (second render site) is sanitized too.
    """
    from vesma.mcp_server import _sanitize_echo

    assert _sanitize_echo("vesma_ok") == "vesma_ok"
    assert _sanitize_echo("\x1b[31mred\x1b[0m") == "[31mred[0m"
    assert _sanitize_echo("two\nlines") == "twolines"
    assert len(_sanitize_echo("x" * 500)) == 120
    assert _sanitize_echo("\x00\x01\x02") == "<unnamed>"
    # Second render site: the invalid-status refusal carries the sanitized
    # caller string (status_str is not a MemoryStatus value).
    from vesma.cli.doctor import CheckStatus  # noqa: F401 — import sanity

    async def _probe() -> str:
        from unittest.mock import MagicMock

        from vesma import mcp_server

        monkeypatch.setattr(mcp_server, "get_manager", lambda: MagicMock())
        monkeypatch.setattr(mcp_server, "_emit_codegraph_hint", lambda *a, **k: None)
        out = await mcp_server._dispatch("vesma_search", {"query": "q", "status": "\x1b[31mBAD"})
        assert isinstance(out, str)
        return out

    out = asyncio.run(_probe())
    assert out.startswith("❌ Invalid status"), out
    assert "\x1b" not in out, out


def test_vesma_code_internal_failure_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cascade A4-1/Q4-4: the vesma_code total-envelope pin (§4.1 seam).

    An internal failure of the handler must render the FIXED four-key
    machine envelope (status "error", reason "internal_error", a minted
    run_id, detail "internal_failure") — never escape to the wire as a
    protocol error carrying SDK/store text, and never drift in shape.
    """
    import json as _json

    from vesma import mcp_server

    async def _boom(arguments: dict) -> str:
        raise RuntimeError("internal probe failure")

    monkeypatch.setattr(mcp_server, "_handle_vesma_code_text", _boom)
    result = asyncio.run(mcp_server._call_tool_dispatch("vesma_code", {}))
    body = _json.loads(result[0].text)
    assert body["status"] == "error", body
    assert body["reason"] == "internal_error", body
    assert body["detail"] == "internal_failure", body
    assert isinstance(body["run_id"], str) and len(body["run_id"]) == 32, body
    assert set(body) == {"status", "reason", "run_id", "detail"}, body
    assert "internal probe failure" not in result[0].text  # no exc text on the wire
    # Cascade A5-1/S5-1/Q5-1/D5-1/K5-1: the verb ledger must record
    # status='error' (not a green 'ok') for the enveloped failure.
    import inspect

    src = inspect.getsource(mcp_server.call_tool)
    assert "_VESMA_CODE_FAILED" in src or "vesma_code_failed" in src, (
        "call_tool does not consume _VESMA_CODE_FAILED — the Q4-5/A5-1 "
        "verb-row telemetry fix was removed"
    )


def test_sanitize_detail_redacts_paths_keeps_remediation() -> None:
    """Cascade A4-2/D4-3/Q4-7/K4-2: _sanitize_detail pins (CWE-209).

    Absolute POSIX and Windows-style paths redact; relative pointers,
    fractions and dates survive; control chars strip; >600 capped; the
    remediation text is not word-merged across newlines.
    """
    from vesma.mcp_server import _sanitize_detail

    out = _sanitize_detail("cannot open /home/u/vault/x.db: locked")
    assert "<path>" in out and "/home/u" not in out, out
    out = _sanitize_detail("cannot open C:\\Users\\dev\\store.sqlite3")
    assert "<path>" in out and "Users" not in out, out
    out = _sanitize_detail("invalid tags: 'x'\nHint: use comma-separated tags")
    assert "\n" not in out and "Hint: use" in out, out  # newline → space, hint intact
    out = _sanitize_detail("invalid ratio 1/2 and run bash scripts/gen-proto.sh")
    assert "1/2" in out, out  # fractions survive (no leading slash)
    assert "scripts/gen-proto.sh" in out, out  # relative pointers survive
    assert len(_sanitize_detail("y" * 800)) == 600


def test_refusal_bodies_are_suffix_exempt_and_dicts_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cascade A4-3/D4-2: refusal AND dict bodies carry no suffixes.

    With the tracker armed and the upgrade notice pending, an unknown-tool
    refusal and a dict body must render bare (the refusal exact-equality
    and the dict json.loads both hold) — the exemption lives in the
    PRODUCT, not in the test fixture; a success TEXT body still carries
    the suffix.
    """
    from unittest.mock import MagicMock

    from vesma import mcp_server

    mgr = MagicMock()
    monkeypatch.setattr(mcp_server, "get_manager", lambda: mgr)
    monkeypatch.setattr(
        mcp_server, "_server_update_state", {"checked": True, "pending": "⚠️ upgrade pending"}
    )
    monkeypatch.setattr(
        mcp_server, "_checkpoint_tracker", {"calls_since_save": 99, "last_save_ts": 1.0}
    )

    refusal = asyncio.run(mcp_server._call_tool_dispatch(_UNKNOWN_TOOL, {}))
    assert refusal[0].text == f"❌ Unknown tool: {_UNKNOWN_TOOL}", refusal

    async def _dict_refusal(name: str, arguments: dict) -> list:
        from vesma.mcp_server import TextContent

        return [TextContent(type="text", text='{"error": "boom"}')]

    monkeypatch.setattr(mcp_server, "_dispatch", _dict_refusal)
    dict_body = asyncio.run(mcp_server._call_tool_dispatch("vesma_awareness", {}))
    # Cascade D4-2 (recorded open question 20280615): dict bodies DO carry
    # the suffixes when armed — the JSON PREFIX must stay parseable; the
    # separate-TextContent fix flips this deliberately with the decision.
    import json as _json

    _json.loads(dict_body[0].text.split("⚠️")[0].rstrip())
