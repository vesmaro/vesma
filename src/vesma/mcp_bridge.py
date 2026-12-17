"""The stdio<->HTTP MCP bridge (one-organism wave, 2026-12-11).

A thin transport bridge between command-based MCP entries (the hub plugin's
``vesma-connector.sh`` shim — but also any manual stdio MCP entry) and the
canon HTTP injector plane (``http://127.0.0.1:8789/mcp/``). The harness
launches this process as a stdio MCP server; every MCP request the harness
sends over stdio is forwarded to the configured streamable-HTTP upstream and
the answer is relayed back untouched.

Discipline (the mcp_front contract, carried over):
* **Identity carrier, never an authorizer** — the bridge authenticates with
  the harness token it was GIVEN (``VESMA_TOKEN`` env, from the plugin's
  sensitive userConfig, or ``VESMA_TOKEN_FILE``, the house envFile); the
  upstream's own gate (the core W1 gate) is the only authority on the plane.
* **No body mutation** — requests and results relay 1:1; the bridge adds
  nothing and strips nothing (an identity carrier adds no semantics).
* **Loopback-only target guard** — the upstream must be loopback http(s):
  the bridge ships the harness token to its target, and pointing it off-box
  would exfiltrate that token. Refuses loudly at startup.
* **Tools-only forwarding** — vesma's MCP surface is tools; the bridge
  forwards ``tools/list`` + ``tools/call`` and relies on the SDK session for
  the protocol bookkeeping (initialize handshake, session id, SSE framing).
* **Loud upstream death** — before serving, one plain JSON-Accept GET probes
  the plane (liveness + the instance-identity header); on any startup
  failure the bridge dies with a structured stderr diagnostic and exit
  code 3 instead of the harness's opaque «Connection closed» (the
  2026-12-17 port-war incident pin: a second deployment had taken the
  canonical endpoint and every initialize died silently).
* **Fail-fast on transport loss** — every forwarded call runs under a respawn
  watchdog (``VESMA_BRIDGE_TOOL_TIMEOUT_S``, default 600 s): a watchdog fire
  or a transport-family exception kills the process loudly so the harness
  respawns a fresh bridge — a dead transport must never leave the harness
  hanging (the 2026-12-16 injector-drop incident).

The mcp SDK is imported lazily inside the entry points (ADR-0023 isolation
guard — the suite runs against conftest stubs, and every other transport
module keeps the real SDK out of its import-time surface).

Token resolution: ``VESMA_TOKEN`` env → ``VESMA_TOKEN_FILE`` (a
``VESMA_TOKEN=...`` line; default ``~/.secrets/vesma-zcode.env``, the house
envFile pattern) → tokenless (the upstream decides auth per request — the
honest 401/403). Never argv, never a file the bridge writes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn, Protocol, TypeVar
from urllib.parse import urlparse

import httpx2

from vesma import __version__
from vesma.service.instance import INSTANCE_HEADER

if TYPE_CHECKING:
    from mcp import ClientSession

logger = logging.getLogger(__name__)

#: The canon MCP plane (the injector; ADR-0050's front is an alternative
#: carrier of the same plane). Loopback by definition — the bridge refuses
#: anything else (C2 guard, same rule as ``mcp_front.validate_target``).
DEFAULT_UPSTREAM = "http://127.0.0.1:8789/mcp/"

#: The bridge ships the harness token to its target — loopback only.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: House envFile default (the ``~/.secrets/*.env`` pattern; 0600).
TOKEN_FILE_DEFAULT = "~/.secrets/vesma-zcode.env"  # nosec B105 - a default PATH to a token file, not a credential value

#: Watchdog seconds per forwarded call (the 2026-12-16 hang incident pin).
TOOL_CALL_TIMEOUT_S_DEFAULT = 600.0

#: The watchdog knob: per-forwarded-call timeout, overridable for tests.
TOOL_CALL_TIMEOUT_ENV = "VESMA_BRIDGE_TOOL_TIMEOUT_S"

_ResultT = TypeVar("_ResultT")

#: The probe's per-request budget. The MCP streamable GET is ALLOWED to be a
#: long-lived SSE listen stream — a compliant server answers a JSON-Accept GET
#: at once; anything still hanging past this budget is alive-but-streaming and
#: simply yields no probe evidence (never a gate, see probe_upstream).
_PROBE_TIMEOUT_S = 5.0


def resolve_upstream() -> str:
    """Upstream URL from ``VESMA_URL`` (or the default), loopback-only guard.

    Raises ValueError on any non-loopback http(s) target: the bridge ships
    the harness token to its target, so an off-box target would exfiltrate
    it. The honest refusal happens at startup, before any token moves.
    """
    upstream = (os.environ.get("VESMA_URL") or DEFAULT_UPSTREAM).strip()
    parsed = urlparse(upstream)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"refusing non-loopback upstream {upstream!r} — the bridge ships the "
            "harness token to its target; loopback http(s) only (mcp_front C2 guard)"
        )
    return upstream


def resolve_token() -> str:
    """Bearer token: ``VESMA_TOKEN`` env → ``VESMA_TOKEN_FILE`` → empty.

    The file form reads a single ``VESMA_TOKEN=...`` line (the house envFile
    pattern, 0600); quotes around the value are stripped. Missing env, file
    and line → ``""`` (tokenless: the upstream decides auth per request).
    """
    token = (os.environ.get("VESMA_TOKEN") or "").strip()
    if token:
        return token
    token_file = os.environ.get("VESMA_TOKEN_FILE") or TOKEN_FILE_DEFAULT
    path = Path(token_file).expanduser()
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line.startswith("VESMA_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def auth_headers(token: str) -> dict[str, str]:
    """The Authorization headers map (empty when the token is empty)."""
    return {"Authorization": f"Bearer {token}"} if token else {}


class _ProbeClient(Protocol):
    """The minimal client surface the liveness probe needs (httpx2-shaped)."""

    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: httpx2.Timeout | float | None = None,
    ) -> Any: ...


class UpstreamEvidence(NamedTuple):
    """Liveness/identity evidence from one plain GET against the upstream."""

    status: int
    instance_id: str | None


async def probe_upstream(client: _ProbeClient, upstream: str) -> UpstreamEvidence | None:
    """One plain JSON-Accept GET against the upstream — evidence only.

    A compliant MCP server answers a GET that does not accept
    ``text/event-stream`` immediately (405/406), which proves something
    serves the endpoint and captures the instance header when the holder
    identifies itself. A transport failure OR a hang (an SSE-listening
    server is alive but silent) yields ``None``. Best-effort diagnostics
    only: the probe NEVER gates the bridge — the honest roundtrip below is
    the gate; the evidence merely annotates its loud death.
    """
    try:
        response = await client.get(
            upstream,
            headers={"Accept": "application/json"},
            timeout=httpx2.Timeout(_PROBE_TIMEOUT_S),
        )
    except Exception:
        return None
    raw = response.headers.get(INSTANCE_HEADER)
    instance_id = raw.strip() if isinstance(raw, str) and raw.strip() else None
    return UpstreamEvidence(status=response.status_code, instance_id=instance_id)


def _die_loud(upstream: str, evidence: UpstreamEvidence | None, detail: str) -> NoReturn:
    """One structured stderr diagnostic, then exit 3 — never a silent death.

    A dead bridge surfaces in the harness as an opaque «Connection closed»;
    this is the one place the operator learns WHY (plane down / token
    rejected / foreign instance on the endpoint) with evidence to act on.
    """
    lines = [f"[vesma-mcp-bridge] ERROR: MCP plane unusable at {upstream} — {detail}"]
    if evidence is None:
        lines.append(
            "  liveness probe got no answer (plane down, or the holder only "
            "answers the streaming contract) — hint: systemctl --user start "
            "vesma-mcp-injector vesma-core, then `vesma service status`"
        )
    else:
        lines.append(
            f"  plane evidence: HTTP {evidence.status}, "
            f"{INSTANCE_HEADER}: {evidence.instance_id or '<none>'}"
        )
        if evidence.status in (401, 403):
            lines.append(
                "  the plane rejected the harness token — either the endpoint "
                "forwards to a FOREIGN vesma instance (a second deployment took "
                "the canonical port; ADR-0049 §3 — give that instance its own "
                "api.port) or the rotated token/listener secret is stale (ADR-0050)."
            )
    lines.append(
        "  verify the holder identity: curl -si http://127.0.0.1:8787/health "
        f"| grep -i '{INSTANCE_HEADER}'"
    )
    print("\n".join(lines), file=sys.stderr)
    raise SystemExit(3)


def resolve_tool_call_timeout() -> float:
    """Watchdog seconds from ``VESMA_BRIDGE_TOOL_TIMEOUT_S`` (default 600).

    A garbage value warns and falls back to the default: a misconfigured
    knob must not turn into a respawn loop.
    """
    raw = (os.environ.get(TOOL_CALL_TIMEOUT_ENV) or "").strip()
    if not raw:
        return TOOL_CALL_TIMEOUT_S_DEFAULT
    try:
        timeout = float(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not a number — using the default %.0fs",
            TOOL_CALL_TIMEOUT_ENV,
            raw,
            TOOL_CALL_TIMEOUT_S_DEFAULT,
        )
        return TOOL_CALL_TIMEOUT_S_DEFAULT
    if timeout <= 0:
        logger.warning(
            "%s=%r must be positive — using the default %.0fs",
            TOOL_CALL_TIMEOUT_ENV,
            raw,
            TOOL_CALL_TIMEOUT_S_DEFAULT,
        )
        return TOOL_CALL_TIMEOUT_S_DEFAULT
    return timeout


def _is_transport_loss(exc: BaseException) -> bool:
    """Transport-level failure vs a protocol-level answer.

    McpError means the upstream ANSWERED (the transport is alive) — that
    class must not kill the bridge. Transport death surfaces as the
    httpx/anyio/OSError/EOF families; the watchdog fire surfaces as
    TimeoutError (an OSError subclass — matched on purpose: a read timeout
    is a transport verdict, not a tool verdict). anyio is imported lazily
    (the ADR-0023 isolation guard keeps the real SDK stack out of the
    import-time surface).
    """
    if isinstance(exc, (OSError, EOFError, ConnectionError, TimeoutError)):
        return True
    if isinstance(exc, httpx2.HTTPError):
        return True
    with contextlib.suppress(ImportError):
        import anyio

        if isinstance(
            exc, (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream)
        ):
            return True
    return False


def _die_for_respawn(reason: str, exc: BaseException | None = None) -> NoReturn:
    """Loud, deliberate process death after a transport verdict.

    After a lost transport the single ClientSession is not reusable, and a
    bridge that stays alive is the eternal-hang class (the 2026-12-16
    incident). ``os._exit`` on purpose: deterministic and immediate, no
    async unwinding to wedge; the harness sees the stdio EOF and respawns
    a fresh bridge on its next MCP call (the respawn mechanism was proven
    live during the same incident).
    """
    detail = f": {exc!r}" if exc is not None else ""
    message = f"[vesma-mcp-bridge] FATAL {reason} — exiting for harness respawn{detail}"
    # The print, not the logger: the errlog capture is guaranteed, the
    # logging config is not — one deterministic FATAL line per death.
    print(message, file=sys.stderr, flush=True)
    os._exit(3)


async def _forward_with_watchdog(awaitable: Awaitable[_ResultT], label: str) -> _ResultT:
    """One forwarded MCP call under the respawn watchdog.

    No forwarded call may outlive the watchdog, and a lost transport must
    kill the process loudly — either way the harness regains control and
    respawns (the 2026-12-16 incident pin: the CLOSE-WAIT silent hang).
    """
    timeout = resolve_tool_call_timeout()
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout)
    except Exception as exc:
        if not _is_transport_loss(exc):
            raise
        _die_for_respawn(f"{label} failed on the transport", exc)


async def _amain(
    upstream: str,
    *,
    client_factory: Callable[[], httpx2.AsyncClient] | None = None,
    stdio_factory: Callable[..., AbstractAsyncContextManager[Any]] | None = None,
) -> None:
    """The bridge loop: HTTP upstream session → stdio server, handlers forward.

    ``client_factory``/``stdio_factory`` are kept as seam parameters for the
    honest roundtrip driver; the production path builds the real httpx2
    client (loopback upstream, harness token) and the real stdio transport.
    """
    token = resolve_token()
    if not token:
        logger.warning(
            "no VESMA_TOKEN env or token file — tokenless: the upstream decides "
            "auth per request (honest 401/403)"
        )
    if client_factory is None:
        client_factory = lambda: httpx2.AsyncClient(  # noqa: E731 — tiny factory
            headers=auth_headers(token),
            timeout=httpx2.Timeout(10.0, read=600.0),
        )
    if stdio_factory is None:
        from mcp.server.stdio import stdio_server

        stdio_factory = stdio_server
    client = client_factory()
    evidence: UpstreamEvidence | None = None
    try:
        evidence = await probe_upstream(client, upstream)
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async with streamable_http_client(upstream, http_client=client) as streams:
            up_read, up_write = streams
            async with ClientSession(up_read, up_write) as session:
                await session.initialize()
                await _serve_bridge(session, stdio_factory=stdio_factory)
    except SystemExit:
        raise
    except KeyboardInterrupt:
        raise
    except BaseException as exc:  # noqa: BLE001 — the loud-death boundary itself (anyio wraps failures in ExceptionGroup)
        _die_loud(upstream, evidence, f"{type(exc).__name__}: {exc}")
    finally:
        await client.aclose()


async def _serve_bridge(
    session: ClientSession,
    *,
    stdio_factory: Callable[..., AbstractAsyncContextManager[Any]],
) -> None:
    """The stdio leg: the forwarding server over the given transport factory."""
    from mcp.server import Server

    async def _on_list_tools(_ctx: Any, _params: Any) -> Any:
        return await _forward_with_watchdog(session.list_tools(), "tools/list")

    async def _on_call_tool(_ctx: Any, params: Any) -> Any:
        arguments = dict(params.arguments) if params.arguments else {}
        return await _forward_with_watchdog(
            session.call_tool(params.name, arguments), f"tools/call:{params.name}"
        )

    server = Server(
        "vesma-mcp-bridge",
        version=__version__,
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
    )
    async with stdio_factory() as (down_read, down_write):
        await server.run(
            down_read,
            down_write,
            server.create_initialization_options(),
        )


def main() -> None:
    """Synchronous entry: resolve the upstream (honest refusal, exit 2), run."""
    try:
        upstream = resolve_upstream()
    except ValueError as exc:
        print(f"[vesma-mcp-bridge] ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_amain(upstream))


if __name__ == "__main__":
    main()
