"""The stdio<->HTTP MCP bridge — unit pins + a real-subprocess roundtrip.

The suite runs against the conftest mcp stubs (ADR-0023 isolation), so the
roundtrip pin drives the REAL transports from a fresh subprocess: a real
uvicorn upstream on loopback, the bridge as a real child over stdio pipes,
and a real SDK client session — no sockets mocked, no stubs involved.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from vesma.mcp_bridge import (
    DEFAULT_UPSTREAM,
    UpstreamEvidence,
    auth_headers,
    probe_upstream,
    resolve_token,
    resolve_upstream,
)

# ── resolve_upstream / token / headers ──────────────────────────────────────


class TestResolveUpstream:
    def test_default_is_the_loopback_injector(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("VESMA_URL", raising=False)
        assert resolve_upstream() == DEFAULT_UPSTREAM
        assert resolve_upstream() == "http://127.0.0.1:8789/mcp/"

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VESMA_URL", "http://127.0.0.1:9999/mcp/")
        assert resolve_upstream() == "http://127.0.0.1:9999/mcp/"

    def test_refuses_non_loopback_http(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VESMA_URL", "http://10.1.2.3/mcp/")
        with pytest.raises(ValueError, match="non-loopback"):
            resolve_upstream()

    def test_refuses_off_box_https(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VESMA_URL", "https://example.com/mcp/")
        with pytest.raises(ValueError, match="non-loopback"):
            resolve_upstream()

    def test_accepts_loopback_https(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VESMA_URL", "https://127.0.0.1:8789/mcp/")
        assert resolve_upstream() == "https://127.0.0.1:8789/mcp/"


class TestResolveToken:
    def test_env_wins_over_file(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("VESMA_TOKEN", "tok-env")
        monkeypatch.setenv("VESMA_TOKEN_FILE", str(tmp_path / "missing.env"))
        assert resolve_token() == "tok-env"

    def test_file_line_with_quotes(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("VESMA_TOKEN", raising=False)
        token_file = tmp_path / "tok.env"
        token_file.write_text('OTHER=1\nVESMA_TOKEN="tok-file"\n', encoding="utf-8")
        monkeypatch.setenv("VESMA_TOKEN_FILE", str(token_file))
        assert resolve_token() == "tok-file"

    def test_missing_everywhere_is_empty(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("VESMA_TOKEN", raising=False)
        monkeypatch.setenv("VESMA_TOKEN_FILE", str(tmp_path / "missing.env"))
        assert resolve_token() == ""

    def test_unreadable_file_is_empty(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("VESMA_TOKEN", raising=False)
        monkeypatch.setenv("VESMA_TOKEN_FILE", str(tmp_path / "nope.env"))
        assert resolve_token() == ""


def test_auth_headers_empty_when_tokenless() -> None:
    assert auth_headers("tok") == {"Authorization": "Bearer tok"}
    assert auth_headers("") == {}


# ── the real-subprocess roundtrip (fresh interpreter: no conftest stubs) ────

_DRIVER = r"""
import asyncio, json, os, sys

def _purge_stubs():
    import sys
    for name in [n for n in list(sys.modules) if n == "mcp" or n.startswith("mcp.")]:
        del sys.modules[name]

_purge_stubs()

import subprocess
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
import mcp.types as types
from starlette.applications import Starlette
from starlette.routing import Mount


async def _amain() -> None:
    async def _on_list_tools(ctx, params):
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="echo",
                    description="echo the text back",
                    inputSchema={"type": "object", "properties": {}},
                )
            ]
        )

    async def _on_call_tool(ctx, params):
        args = dict(params.arguments or {})
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="echo:" + str(args.get("text", "")))]
        )

    server = Server("fake-upstream", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool)
    manager = StreamableHTTPSessionManager(server, json_response=True, stateless=True)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _lifespan(app):
        async with manager.run():
            yield

    app = Starlette(lifespan=_lifespan, routes=[Mount("/", app=manager.handle_request)])
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    uv = uvicorn.Server(config)
    serve_task = asyncio.create_task(uv.serve())
    while not uv.started:
        await asyncio.sleep(0.05)
    port = uv.servers[0].sockets[0].getsockname()[1]
    env = dict(os.environ)
    env["VESMA_URL"] = "http://127.0.0.1:%d/mcp/" % port
    env.pop("VESMA_TOKEN", None)
    env["VESMA_TOKEN_FILE"] = "/nonexistent/env/file"
    import tempfile

    errlog_path = os.path.join(tempfile.gettempdir(), "vesma-bridge-child-stderr.log")
    try:
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "vesma.mcp_bridge"], env=env
        )
        with open(errlog_path, "w") as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    tools = await client.list_tools()
                    call = await client.call_tool("echo", {"text": "hi"})
                    print(
                        json.dumps(
                            {
                                "tools": [t.name for t in tools.tools],
                                "answer": call.content[0].text,
                                "isError": call.is_error,
                            }
                        )
                    )
    except BaseException:
        sys.stderr.write("BRIDGE-CHILD-STDERR:\n")
        sys.stderr.write(open(errlog_path).read()[-3500:])
        raise
    finally:
        uv.should_exit = True
        await serve_task


asyncio.run(_amain())
"""


def test_bridge_roundtrip_real_subprocess(tmp_path: Path) -> None:
    """The REAL transports, end to end: uvicorn upstream on loopback, the
    bridge as a real child over stdio pipes, a real SDK client session —
    driven from a fresh interpreter (no conftest stubs in the chain)."""
    driver = tmp_path / "bridge_roundtrip_driver.py"
    driver.write_text(_DRIVER, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(driver)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert proc.returncode == 0, (
        f"driver failed rc={proc.returncode}\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr[-4000:]}"
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["tools"] == ["echo"]
    assert payload["answer"] == "echo:hi"
    assert payload["isError"] is False


_HANG_DRIVER = r"""
import asyncio, json, os, sys, tempfile

def _purge_stubs():
    import sys
    for name in [n for n in list(sys.modules) if n == "mcp" or n.startswith("mcp.")]:
        del sys.modules[name]

_purge_stubs()

import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
import mcp.types as types
from starlette.applications import Starlette
from starlette.routing import Mount


async def _amain() -> None:
    async def _on_list_tools(ctx, params):
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="hang",
                    description="never answers — the dead-transport stand-in",
                    inputSchema={"type": "object", "properties": {}},
                )
            ]
        )

    async def _on_call_tool(ctx, params):
        await asyncio.Event().wait()  # never set: the silent-hang stand-in

    server = Server("fake-upstream", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool)
    manager = StreamableHTTPSessionManager(server, json_response=True, stateless=True)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _lifespan(app):
        async with manager.run():
            yield

    app = Starlette(lifespan=_lifespan, routes=[Mount("/", app=manager.handle_request)])
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    uv = uvicorn.Server(config)
    serve_task = asyncio.create_task(uv.serve())
    while not uv.started:
        await asyncio.sleep(0.05)
    port = uv.servers[0].sockets[0].getsockname()[1]
    env = dict(os.environ)
    env["VESMA_URL"] = "http://127.0.0.1:%d/mcp/" % port
    env.pop("VESMA_TOKEN", None)
    env["VESMA_TOKEN_FILE"] = "/nonexistent/env/file"
    env["VESMA_BRIDGE_TOOL_TIMEOUT_S"] = "1"
    errlog_path = os.path.join(tempfile.gettempdir(), "vesma-bridge-hang-child-stderr.log")
    try:
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "vesma.mcp_bridge"], env=env
        )
        with open(errlog_path, "w") as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    loop = asyncio.get_event_loop()
                    t0 = loop.time()
                    try:
                        await asyncio.wait_for(client.call_tool("hang", {}), timeout=30)
                        print(json.dumps({"verdict": "UNEXPECTED-ANSWER"}), flush=True)
                        os._exit(0)
                    except asyncio.TimeoutError:
                        print(json.dumps({"verdict": "HARNESS-STALL"}), flush=True)
                        os._exit(0)
                    except BaseException as exc:
                        elapsed = loop.time() - t0
                        print(
                            json.dumps(
                                {
                                    "verdict": "CONTROL-REGAINED",
                                    "elapsed_s": round(elapsed, 1),
                                    "exc": type(exc).__name__,
                                }
                            ),
                            flush=True,
                        )
                        # The SDK's stdio teardown wedges after a violent child
                        # death (and shrugs SIGTERM off) — the verdict is in,
                        # leave before the unwind.
                        os._exit(0)
    finally:
        uv.should_exit = True
        await serve_task


asyncio.run(_amain())
"""


def test_bridge_exits_on_dead_upstream_call(tmp_path: Path) -> None:
    """The 2026-12-16 incident pin: a forwarded call whose upstream never
    answers must NOT hold the harness forever. The bridge watchdog kills
    the child and the client regains control (the respawn class) — an
    eternal silent hang (HARNESS-STALL) fails this test."""
    driver = tmp_path / "bridge_hang_driver.py"
    driver.write_text(_HANG_DRIVER, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(driver)],
        capture_output=True,
        text=True,
        timeout=90,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert proc.returncode == 0, (
        f"driver failed rc={proc.returncode}\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr[-4000:]}"
    )
    verdict = json.loads(proc.stdout.strip().splitlines()[-1])
    assert verdict["verdict"] == "CONTROL-REGAINED", verdict
    # 1 s watchdog + SDK teardown overhead; generous for slow CI, still
    # two orders of magnitude under the eternal hang it pins against.
    assert verdict["elapsed_s"] < 15, verdict


# ── loud upstream death: the 2026-12-17 port-war incident pin ───────────────


class _StubResponse:
    def __init__(self, status_code: int, headers: dict[str, str]) -> None:
        self.status_code = status_code
        self.headers = headers


class _StubClient:
    def __init__(
        self, response: _StubResponse | None = None, error: Exception | None = None
    ) -> None:
        self._response = response
        self._error = error

    async def get(self, url: str, **kwargs: Any) -> _StubResponse:
        if self._error is not None:
            raise self._error
        assert self._response is not None
        return self._response


def test_probe_transport_failure_yields_no_evidence() -> None:
    client = _StubClient(error=OSError("connection refused"))
    assert asyncio.run(probe_upstream(client, "http://127.0.0.1:9/mcp/")) is None


def test_probe_captures_status_and_instance_header() -> None:
    client = _StubClient(response=_StubResponse(401, {"X-Vesma-Instance-Id": " abc123def45 "}))
    evidence = asyncio.run(probe_upstream(client, "http://127.0.0.1:8789/mcp/"))
    assert evidence == UpstreamEvidence(status=401, instance_id="abc123def45")


def test_probe_missing_header_is_none() -> None:
    client = _StubClient(response=_StubResponse(200, {}))
    evidence = asyncio.run(probe_upstream(client, "http://127.0.0.1:8789/mcp/"))
    assert evidence == UpstreamEvidence(status=200, instance_id=None)


def _bridge_env(upstream: str) -> dict[str, str]:
    env = dict(os.environ)
    env["VESMA_URL"] = upstream
    env.pop("VESMA_TOKEN", None)
    env["VESMA_TOKEN_FILE"] = "/nonexistent/env/file"
    return env


def test_bridge_dead_plane_exits_3_with_loud_stderr() -> None:
    """Plane down → exit 3 + structured stderr (never the silent death)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.run(
        [sys.executable, "-m", "vesma.mcp_bridge"],
        input="",
        capture_output=True,
        text=True,
        timeout=60,
        env=_bridge_env(f"http://127.0.0.1:{port}/mcp/"),
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert proc.returncode == 3, proc.stderr[-2000:]
    assert "[vesma-mcp-bridge] ERROR" in proc.stderr
    assert "no answer" in proc.stderr


_REJECT_DRIVER = r"""
import asyncio, json, os, subprocess, sys
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route


async def _amain() -> None:
    async def deny(request):
        return JSONResponse(
            {"detail": "denied"},
            status_code=401,
            headers={"X-Vesma-Instance-Id": "deadbeefcafe"},
        )

    app = Starlette(routes=[Route("/{rest:path}", deny, methods=["GET", "POST"])])
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    uv = uvicorn.Server(config)
    serve_task = asyncio.create_task(uv.serve())
    while not uv.started:
        await asyncio.sleep(0.05)
    port = uv.servers[0].sockets[0].getsockname()[1]
    env = dict(os.environ)
    env["VESMA_URL"] = "http://127.0.0.1:%d/mcp/" % port
    env.pop("VESMA_TOKEN", None)
    env["VESMA_TOKEN_FILE"] = "/nonexistent/env/file"
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "vesma.mcp_bridge"],
        input="",
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        cwd=os.environ["VESMA_REPO_ROOT"],
    )
    uv.should_exit = True
    await serve_task
    print(json.dumps({"rc": proc.returncode, "stderr": proc.stderr[-1500:]}))


asyncio.run(_amain())
"""


def test_bridge_token_rejected_exits_3_with_instance_evidence(tmp_path: Path) -> None:
    """A 401 plane (foreign instance or stale token) → exit 3 + evidence."""
    driver = tmp_path / "bridge_reject_driver.py"
    driver.write_text(_REJECT_DRIVER, encoding="utf-8")
    repo_root = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ)
    env["VESMA_REPO_ROOT"] = repo_root
    proc = subprocess.run(
        [sys.executable, str(driver)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=repo_root,
        env=env,
    )
    assert proc.returncode == 0, (
        f"driver failed rc={proc.returncode}\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr[-4000:]}"
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["rc"] == 3
    assert "HTTP 401" in payload["stderr"]
    assert "deadbeefcafe" in payload["stderr"]
    assert "FOREIGN" in payload["stderr"]
