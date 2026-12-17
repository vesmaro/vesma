"""vesma-mcp-injector: loopback auth-injecting reverse proxy for the vesma MCP core.

ArchCom 2026-11-06 (protocol + contract
``2026-11-06-mcp-token-seamless-injector``, memory card dbf0e063): seamless
MCP access for ageless harness sessions. Per request the proxy re-reads the
agent token file and injects exactly one fresh Bearer to the core; the
client authenticates to the proxy with a static listener secret. MCP-blind:
JSON-RPC bodies and Mcp-Session-Id pass through untouched; only the
Authorization header is rewritten.

This module is the CANONICAL SOURCE of the injector (Phase 1 product wave,
2026-11-08): the host-local deployment at ``~/.local/bin/vesma-mcp-injector``
is a byte-compatible copy of this artifact ported at SHA db209fc4... — the
live unit keeps running until its next update absorbs the repo form. Run as
``python -m vesma.mcp_injector --port 8789 --token-file <f> --secret-file <f>``
(same flags as the deployed script); stdlib only at runtime — the one
cross-module constant (``INSTANCE_HEADER``) is imported from
:mod:`vesma.service.instance` when the package is importable and falls
back to the pinned literal otherwise (a bare-python3 copy stays
bootable; the fallback literal is drift-pinned against the canonical
constant by tests).

ROTATION INVARIANT (contract section 5): rotation period (12h, 2x/day) must
stay strictly below the token TTL (24h). The one 401 retry on file change
closes the millisecond boundary race around the atomic token-file replace.
Both layers are mandatory; do not revert to a daily cadence.

Security posture:
  - binds 127.0.0.1 only (IPv4 literal; never 0.0.0.0, never "localhost");
  - peer-check on accept: any non-127.0.0.1 peer is dropped with a WARN
    (contract T6 — loopback TCP has no uid boundary, defense-in-depth on
    top of the bind);
  - upstream connections: 2s CONNECT timeout, NO read timeout (long SSE /
    tool-call streams must never be cut by an idle-read timer);
  - rate limiter: global sliding window, default 100 requests / 10s
    (--rate-max / --rate-window-sec). A bursty harness may raise it; a 429
    here is load-shedding, NOT an auth failure;
  - listener secret compared via hmac.compare_digest; mismatch -> bare 403;
  - client Authorization is always stripped, never forwarded upstream;
  - token/secret file unreadable -> fail-closed 503, core sees no garbage;
  - startup refuses to run unless both files are 0600 and owned by euid;
  - upstream instance pin (ADR-0058 §5, Now-P0f): at startup the injector
    probes ``GET {upstream}/health`` (its OWN outbound diagnostic request,
    never routed through the proxy path-allowlist) and reads the
    ``X-Vesma-Instance-Id`` header. With ``--expected-instance-id`` (or
    ``VESMA_EXPECT_INSTANCE_ID``) set, a mismatch — or an unreachable
    upstream ("plane down") — is a loud exit-2 refusal: the injector never
    silently forwards traffic to a foreign core (CWE-441 confused deputy,
    the 2026-12-17 port-war incident class). With the pin unset the
    injector warns "pinning OFF (operator opt-out)", logs the discovered
    id, and serves as before;
  - mid-flight pin re-verification (ADR-0058 §5 fix wave, cascade P2;
    capture window closed by the F-1 fix round): every FRESH upstream
    connection is identity-gated BEFORE any credential is written to it —
    the credential-free ``GET {upstream}/health`` probe (startup mechanics
    and budget) travels first on that very connection, and only a verified
    identity lets the credentialed request onto the same socket (TCP binds
    a connection terminally to its peer process, so a foreign holder that
    captures the port mid-session receives no Bearer token at all — the
    response-side check alone left a one-request window for the 24h TTL
    token). The pin is additionally re-checked on EVERY upstream answer
    before any byte of it reaches the client (the backstop leg). A
    mismatch — or an absent ``X-Vesma-Instance-Id`` on a proven-alive
    answer, or a connection whose probe cannot verify the identity at all
    (plane down mid-session) — is the same loud death-for-respawn class as
    the bridge transport loss: a deterministic FATAL line + ``os._exit(2)``
    (the unit's ``Restart=always`` + ``StartLimitIntervalSec=0`` respawns
    into the startup gate, which keeps refusing while the foreign holder
    or the downtime persists — a loud restart loop in the journal is the
    intended posture). A core that moved mid-session is never silently
    forwarded to;
  - logs carry statuses and timings only, never headers, bodies or secrets.

Fix wave 2026-11-06 (ArchCom contract T6 + review): peer-check on accept,
2s upstream connect timeout, minimal healthz body, no upstream Server/Date
duplication, peer in the structured request line, 413 drains then closes
the connection, DELETE forwards its body with a consistent Content-Length.

Known SEC-03 behavior (documented, deliberate): a GET that carries a request
body is forwarded bodyless — GET bodies are never read or drained. An HTTP
client MUST NOT send a body with GET; the MCP streamable-HTTP transport never
does. A GET-with-body therefore desyncs the keep-alive framing of that
particular client connection (the unread bytes are misparsed as the next
request line); every other connection and all MCP traffic is unaffected.
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import http.client
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NoReturn

try:
    from vesma.service.instance import INSTANCE_HEADER
except ImportError:  # bare-python3 artifact mode: no vesma package (or its
    # service deps) importable — the pinned literal keeps the standalone copy
    # bootable; drift against the canonical constant is pinned by tests.
    INSTANCE_HEADER = "X-Vesma-Instance-Id"

LOG = logging.getLogger("vesma-mcp-injector")

# Hop-by-hop headers (RFC 9110 7.6.1) - never forwarded in either direction.
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}

# Response headers the proxy restates itself (send_response emits its own
# Server/Date) - forwarding the upstream pair would duplicate them.
RESTATE_HEADERS = {"server", "date"}

CONNECT_TIMEOUT_S = 2.0  # upstream CONNECT only; reads stay unbounded (SSE)

#: The startup instance-pin probe budget (ADR-0058 §5): a stalled foreign
#: holder must not wedge the injector start past this.
PIN_PROBE_TIMEOUT_S = 5.0

#: The probe path — the core's own unauthenticated liveness endpoint. The
#: probe is the injector's OUTBOUND diagnostic: it never travels through the
#: proxy request path, so the path-allowlist does not (and must not) admit it.
PIN_PROBE_PATH = "/health"

#: The env form of the pin (CLI ``--expected-instance-id`` wins over it).
EXPECTED_INSTANCE_ENV = "VESMA_EXPECT_INSTANCE_ID"


class _UpstreamConnection(http.client.HTTPConnection):
    """Upstream socket with a 2s CONNECT timeout and NO read timeout.

    http.client's ``timeout`` applies to every socket op, so it cannot be
    used as-is: an idle-read timer would cut long SSE/tool-call streams.
    Instead: connect under the timeout, then unarm it for the data phase.
    """

    def connect(self) -> None:
        super().connect()
        self.sock.settimeout(None)


class _Cfg:
    """Runtime configuration; populated exactly once in :func:`main`."""

    listen_host: str
    listen_port: int
    up_host: str
    up_port: int
    token_file: str
    secret_file: str
    allowed_paths: tuple[str, ...]
    no_sse_get: bool
    max_body: int
    rate_max: int
    rate_window: float
    rate_events: deque[float]
    rate_lock: threading.Lock
    conn_sem: threading.BoundedSemaphore
    expected_instance_id: str | None
    started: float


CFG = _Cfg()


def _strict_file_check(path: str, what: str) -> str | None:
    """Return an error string if the credential file violates policy, else None."""
    try:
        st = os.stat(path)
    except OSError as exc:
        return f"{what}: {path}: {exc.strerror}"
    if not os.path.isfile(path):
        return f"{what}: {path}: not a regular file"
    if st.st_mode & 0o777 != 0o600:
        return f"{what}: {path}: mode is {oct(st.st_mode & 0o777)}, must be 0600"
    if st.st_uid != os.geteuid():
        return f"{what}: {path}: owner uid {st.st_uid} != euid {os.geteuid()}"
    if not (0 < st.st_size < 4096):
        return f"{what}: {path}: size {st.st_size} outside (0, 4096)"
    return None


def _read_credential(path: str) -> bytes | None:
    """Read a credential file; on any error log strerror only and return None."""
    try:
        with open(path, "rb") as fh:
            data = fh.read().strip()
        return data or None
    except OSError as exc:
        LOG.error("credential file unreadable: %s: %s", path, exc.strerror)
        return None


def _resolve_expected_instance_id(cli_value: str | None) -> str | None:
    """The pin: explicit CLI flag first, then ``VESMA_EXPECT_INSTANCE_ID``.

    Whitespace-only forms are unset. The value is never validated against
    the instance-id grammar here: a malformed pin simply never matches and
    fails loud at startup, which is the correct operator-visible outcome.
    """
    for value in (cli_value, os.environ.get(EXPECTED_INSTANCE_ENV)):
        if value is not None and value.strip():
            return value.strip()
    return None


def _send_instance_probe(
    conn: http.client.HTTPConnection,
) -> tuple[int | None, str | None, str | None]:
    """One GET ``{upstream}/health`` over an EXISTING connection.

    Shared body of the startup and mid-flight instance probes (ADR-0058
    §5): the request is the injector's own diagnostic — NOT a proxied one:
    it carries no Authorization header (the core's /health is
    unauthenticated) and does not consult the path-allowlist.
    ``status``/``id`` are None on transport failure with ``error`` carrying
    the strerror-class reason; a protocol-garbage answer is named by its
    exception class only — foreign answer bytes never reach a log.
    """
    try:
        conn.request("GET", PIN_PROBE_PATH, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        resp.read()  # drain the small body: close() with unread data sends RST
        raw = resp.getheader(INSTANCE_HEADER)
        instance_id = raw.strip() if isinstance(raw, str) and raw.strip() else None
        return resp.status, instance_id, None
    except (OSError, http.client.HTTPException) as exc:
        reason: str | None = exc.strerror if isinstance(exc, OSError) else type(exc).__name__
        return None, None, reason or repr(exc)


def _probe_upstream_instance() -> tuple[int | None, str | None, str | None]:
    """One outbound GET ``{upstream}/health``; return (status, id, error).

    The startup form of the probe (ADR-0058 §5): its own connection with
    the full probe budget, closed afterwards. The mid-flight gate rides the
    forward's own connection instead (:meth:`InjectorHandler.
    _gate_upstream_identity`).
    """
    conn = http.client.HTTPConnection(CFG.up_host, CFG.up_port, timeout=PIN_PROBE_TIMEOUT_S)
    try:
        return _send_instance_probe(conn)
    finally:
        with contextlib.suppress(Exception):  # best-effort close
            conn.close()


def _verify_upstream_pin() -> int | None:
    """Startup instance-pin gate (ADR-0058 §5). Returns a refusal exit code
    (2) or None to proceed.

    Outcomes:
    - pin set, upstream answers with the SAME id  -> INFO, proceed;
    - pin set, DIFFERENT id (or none — a non-vesma holder does not send
      the header)  -> loud exit-2 mismatch diagnosis with both ids;
    - pin set, upstream unreachable  -> loud exit-2 "plane down" refusal,
      honestly distinct from a mismatch (the core may simply not be up yet);
    - pin unset  -> WARNING "pinning OFF (operator opt-out)" plus the
      discovered id, proceed (proxy behavior is unchanged in this mode).

    All messages are reason-free: ids and statuses only, never tokens or
    Authorization values (the probe carries no credentials at all).
    """
    status, actual, error = _probe_upstream_instance()
    expected = CFG.expected_instance_id

    if expected is None:
        LOG.warning("pinning OFF (operator opt-out)")
        if status is None:
            LOG.warning(
                "could not discover upstream instance id: %s:%d not answering (%s)",
                CFG.up_host,
                CFG.up_port,
                error or "no answer",
            )
        else:
            LOG.info("upstream instance id: %s", actual or "<absent>")
        return None

    if status is None:
        LOG.error(
            "refusing to start: upstream plane down — %s:%d gave no answer "
            "within %ds (%s); the instance pin cannot be verified against a "
            "dead endpoint",
            CFG.up_host,
            CFG.up_port,
            int(PIN_PROBE_TIMEOUT_S),
            error or "no answer",
        )
        LOG.error(
            "hint: start the core first; if a foreign deployment holds the "
            "endpoint, see ADR-0058 / `vesma service status --all`"
        )
        return 2

    if actual != expected:
        LOG.error(
            "refusing to start: upstream instance mismatch — expected %s: %s, "
            "actual: %s (probe HTTP %d at %s:%d)",
            INSTANCE_HEADER,
            expected,
            actual or "<absent>",
            status,
            CFG.up_host,
            CFG.up_port,
        )
        LOG.error(
            "hint: a second deployment may have taken the endpoint — see "
            "ADR-0058 / `vesma service status --all`"
        )
        return 2

    LOG.info("pinned to instance %s", actual)
    return None


def _die_for_pin_mismatch(expected: str, actual: str | None) -> NoReturn:
    """Loud death-for-respawn on a MID-FLIGHT pin mismatch (ADR-0058 §5).

    The startup probe verified the pin once (:func:`_verify_upstream_pin`);
    this is the re-verification leg. The core moved (re-minted identity),
    was replaced by a foreign deployment, or stopped identifying itself —
    a proxy that stays alive past that point is the confused-deputy class
    the pin exists to close (CWE-441, the 2026-12-17 port-war incident).

    ``os._exit`` on purpose, mirroring the bridge's ``_die_for_respawn``
    (ADR-0052 transport-loss verdict): deterministic and immediate from a
    handler thread, no unwinding to wedge a ThreadingHTTPServer worker;
    the unit's ``Restart=always`` + ``StartLimitIntervalSec=0`` respawns
    the injector and the startup probe re-refuses while the foreign holder
    persists — a loud restart loop in the journal is the intended
    fail-loud posture. The print, not the logger: one deterministic FATAL
    line per death on stderr (the unit's StandardError=journal captures
    it; the logging config is not a given in every embedding).

    Reason-free by contract: the header name, both ids and the endpoint
    only — never headers, bodies or credential values.
    """
    print(
        f"[vesma-mcp-injector] FATAL: upstream instance mismatch mid-flight — "
        f"expected {INSTANCE_HEADER}: {expected}, actual: {actual or '<absent>'} "
        f"(at {CFG.up_host}:{CFG.up_port}) — exiting for unit respawn",
        file=sys.stderr,
        flush=True,
    )
    print(
        "hint: the endpoint's identity changed after startup — see ADR-0058 / "
        "`vesma service status --all`",
        file=sys.stderr,
        flush=True,
    )
    os._exit(2)


def _die_for_probe_failure(error: str | None) -> NoReturn:
    """Loud death-for-respawn when the mid-flight identity probe cannot
    verify the connection (ADR-0058 §5 fix round 2, cascade F-1).

    The pinned injector's contract is to write a credential only past a
    verified identity; a connection whose probe gets no verifiable answer
    (connect refusal, protocol garbage, stall past the probe budget) is
    exactly as unverifiable as a mismatched one — holding the connection
    open would only invite the next forward to trust it. Honestly distinct
    from a mismatch (the plane may simply be restarting — the same
    distinction the startup gate draws, pinned by tests), but the same
    ``os._exit(2)`` death-for-respawn class as
    :func:`_die_for_pin_mismatch`, which carries the mechanics rationale
    (deterministic exit from a handler thread; ``Restart=always`` +
    ``StartLimitIntervalSec=0`` respawn into the startup gate).

    Reason-free by contract: endpoint, budget and the strerror-class
    reason only — never headers, bodies or credential values.
    """
    print(
        f"[vesma-mcp-injector] FATAL: upstream identity probe failed mid-flight — "
        f"no verifiable answer from {CFG.up_host}:{CFG.up_port} "
        f"({error or 'no answer'}, budget {int(PIN_PROBE_TIMEOUT_S)}s) "
        f"— exiting for unit respawn",
        file=sys.stderr,
        flush=True,
    )
    print(
        "hint: the pinned plane went down mid-session — see ADR-0058 / "
        "`vesma service status --all`",
        file=sys.stderr,
        flush=True,
    )
    os._exit(2)


def _rate_allow() -> bool:
    """Global sliding-window rate limit (protects the core from local runaways)."""
    now = time.monotonic()
    with CFG.rate_lock:
        while CFG.rate_events and now - CFG.rate_events[0] > CFG.rate_window:
            CFG.rate_events.popleft()
        if len(CFG.rate_events) >= CFG.rate_max:
            return False
        CFG.rate_events.append(now)
        return True


class InjectorHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "vesma-mcp-injector/1.0"
    sys_version = ""
    timeout = 120  # request-line/body stall guard; SSE waits happen upstream

    # -- plumbing ---------------------------------------------------------

    def handle(self) -> None:
        # T6 peer-check on accept: a non-loopback peer never reaches request
        # parsing. The 127.0.0.1 bind is the primary gate; this is the
        # defense-in-depth layer the contract mandates for loopback TCP
        # (no uid boundary at TCP level).
        if self.client_address[0] != "127.0.0.1":
            LOG.warning("peer rejected (non-loopback): %s", self.client_address[0])
            with contextlib.suppress(OSError):
                self.wfile.write(
                    b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
            self.close_connection = True
            return
        super().handle()

    def log_message(self, fmt: str, *args: object) -> None:
        LOG.info("peer=127.0.0.1:%d %s", self.client_address[1], fmt % args)

    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _bare_deny(self, status: int) -> None:
        # Deliberately reason-free body: no oracle for wrong-listener probes.
        self._send_json(status, {"detail": "denied"} if status == 403 else {"detail": "rejected"})

    # -- health ------------------------------------------------------------

    def _healthz(self) -> None:
        token_ok = _read_credential(CFG.token_file) is not None
        try:
            with socket.create_connection((CFG.up_host, CFG.up_port), timeout=1.0):
                upstream_ok = True
        except OSError:
            upstream_ok = False
        # Contract shape: {ok, token_file_readable, upstream_tcp_ok} - no
        # versions, no pids/uptime, no file paths (error strings leak them).
        self._send_json(
            200,
            {
                "ok": True,
                "token_file_readable": token_ok,
                "upstream_tcp_ok": upstream_ok,
            },
        )

    # -- request entry points ----------------------------------------------

    def do_GET(self) -> None:
        self._proxy("GET")

    def do_POST(self) -> None:
        self._proxy("POST")

    def do_DELETE(self) -> None:
        self._proxy("DELETE")

    def do_OPTIONS(self) -> None:
        self._proxy("OPTIONS")

    # -- core --------------------------------------------------------------

    def _proxy(self, method: str) -> None:
        t0 = time.monotonic()
        path = self.path

        norm = path.split("?", 1)[0]
        if norm != "/":
            norm = norm.rstrip("/")
        if norm == "/healthz":
            self._healthz()
            return

        if norm not in CFG.allowed_paths:
            LOG.info("%s %s -> 404 (path not allowed)", method, path)
            self._send_json(404, {"detail": "not found"})
            self.close_connection = True  # request body never read
            return

        # 1. Listener secret: check, and treat as the ONLY client credential.
        secret = _read_credential(CFG.secret_file)
        if secret is None:
            # fail-closed before any body handling - close the connection
            # (same desync class as the 413 path)
            self._send_json(503, {"detail": "auth source unavailable"})
            self.close_connection = True
            return
        presented = self.headers.get("Authorization", "")
        if not (
            presented.startswith("Bearer ")
            and hmac.compare_digest(presented[7:].strip().encode("utf-8", "replace"), secret)
        ):
            LOG.warning("listener auth mismatch peer=127.0.0.1:%d", self.client_address[1])
            self._bare_deny(403)
            self.close_connection = True  # request body never read
            return

        # 2. Method gates.
        if method == "OPTIONS":
            self.send_response(405)
            self.send_header("Allow", "GET, POST, DELETE")
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.close_connection = True  # request body never read
            return
        if method == "GET" and CFG.no_sse_get:
            LOG.info("GET %s -> 405 (sse disabled by policy)", path)
            self.send_response(405)
            self.send_header("Allow", "POST, DELETE")
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.close_connection = True  # request body never read
            return
        if method not in ("GET", "POST", "DELETE"):
            self._bare_deny(405)
            self.close_connection = True  # request body never read
            return

        # 3. Load shedding before the core sees anything.
        if not _rate_allow():
            self._send_json(429, {"detail": "rate limited"})
            self.close_connection = True  # request body never read
            return
        if not CFG.conn_sem.acquire(blocking=False):
            self._send_json(503, {"detail": "overloaded"})
            self.close_connection = True  # request body never read
            return

        try:
            status, retried, changed = self._forward(method, path)
        finally:
            CFG.conn_sem.release()
        LOG.info(
            "peer=127.0.0.1:%d %s %s -> %s dur_ms=%d retried=%s token_changed=%s",
            self.client_address[1],
            method,
            path,
            status,
            int((time.monotonic() - t0) * 1000),
            retried,
            changed,
        )

    def _forward(self, method: str, path: str) -> tuple[int, bool, bool]:
        token = _read_credential(CFG.token_file)
        if token is None:
            # fail-closed 503 BEFORE the request body is read - the unread
            # body would desync a keep-alive connection, so it must close
            self._send_json(503, {"detail": "auth source unavailable"})
            self.close_connection = True
            return 503, False, False

        body = b""
        if method in ("POST", "DELETE"):
            te = self.headers.get("Transfer-Encoding", "").lower()
            if "chunked" in te:
                self._send_json(411, {"detail": "length required"})
                # chunked body bytes (if any) were never read - the connection
                # must not be reused in that state
                self.close_connection = True
                return 411, False, False
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                self._send_json(400, {"detail": "bad content-length"})
                self.close_connection = True  # request body never read
                return 400, False, False
            if length > CFG.max_body:
                # Answer first (the client may stall mid-body), then drain
                # best-effort with a stall guard; the connection closes either
                # way - unread bytes must never desync a keep-alive.
                self._send_json(413, {"detail": "request body too large"})
                self._drain_request_body(length)
                self.close_connection = True
                return 413, False, False
            if length:
                try:
                    body = self.rfile.read(length)
                except OSError:
                    self._send_json(400, {"detail": "bad request body"})
                    self.close_connection = True  # body partially read
                    return 400, False, False
                if len(body) != length:
                    self._send_json(400, {"detail": "short request body"})
                    self.close_connection = True  # body partially read
                    return 400, False, False

        resp = self._upstream(method, path, body, token)
        if resp is not None:
            self._verify_pinned_response(resp)  # ADR-0058 §5: may os._exit(2)
        retried = changed = False
        if resp is not None and resp.status == 401:
            # One retry, ONLY if the token file changed between attempts.
            # 401 means the core rejected the request pre-dispatch (no side
            # effects), so the retry is application-safe. A stable invalid
            # token produces no retry: genuine auth failures stay visible.
            fresh = _read_credential(CFG.token_file)
            if fresh is not None and fresh != token:
                changed = True
                retried = True
                with contextlib.suppress(Exception):  # best-effort close
                    resp.close()
                LOG.warning("401 with changed token file, retrying once")
                resp = self._upstream(method, path, body, fresh)
                if resp is not None:
                    self._verify_pinned_response(resp)  # the retry answer too
        if resp is not None:
            self._stream_response(resp, method)
        return (resp.status if resp is not None else 502), retried, changed

    def _drain_request_body(self, length: int) -> None:
        """Best-effort drain of an unread request body with a short stall
        guard - bounded work; the caller closes the connection afterwards."""
        try:
            self.connection.settimeout(1.0)
            remaining = min(length, 4 * 1024 * 1024)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                self.connection.settimeout(self.timeout)

    def _verify_pinned_response(self, resp: http.client.HTTPResponse) -> None:
        """Mid-flight pin re-verification (ADR-0058 §5 fix wave, cascade P2).

        Every upstream answer is checked BEFORE any byte of it reaches the
        client — both the first attempt and the 401-retry, so a foreign
        holder never even receives the retry. The header being absent on a
        proven-alive HTTP answer is mismatch-class: the real core names its
        instance on every response (the API middleware attaches the header
        unconditionally), so silence means the endpoint is no longer ours.

        Since the F-1 fix round this is the BACKSTOP leg: the connection is
        already identity-gated by the credential-free probe before its
        first credentialed byte (:meth:`_gate_upstream_identity`), and a
        ``Connection: close`` probe answer dies at that gate outright
        (cascade round 3 — the verified socket comes back closed, so the
        gate refuses instead of letting the credential auto-open an
        ungated one). What remains here is the per-response backstop: any
        answer arriving past the gate — e.g. the probe-to-send gap where
        the verified peer silently closes and the credentialed send would
        ride a fresh socket — is disbelieved and kills the injector. The
        injector opens one upstream connection per forward, so per-forward
        IS per-(re)connect — the gate repeats on every fresh connection
        after a transport loss. Opt-out mode (pin unset) is unchanged by
        design.
        """
        expected = CFG.expected_instance_id
        if expected is None:
            return
        raw = resp.getheader(INSTANCE_HEADER)
        actual = raw.strip() if isinstance(raw, str) and raw.strip() else None
        if actual == expected:
            return
        _die_for_pin_mismatch(expected, actual)

    def _gate_upstream_identity(self, conn: _UpstreamConnection, expected: str) -> None:
        """Identity gate on a FRESH upstream connection, before any
        credential touches it (ADR-0058 §5 fix round 2, cascade F-1).

        The startup probe gates the bind once; this leg closes the
        mid-flight capture window the response-side check alone cannot:
        without it the FIRST forward after a foreign process takes the
        endpoint delivers the Bearer token (24h TTL) to the wrong holder
        before any answer can be disbelieved. The credential-free probe —
        same mechanics, path and budget as the startup probe — travels
        FIRST on THIS very connection; only a verified identity lets the
        credentialed request onto it. The verdict is cached per connection
        by construction: exactly one probe per connection open (the
        injector opens one connection per forward; the 401-retry opens
        another), and no send on an already-verified socket ever re-probes.

        Deaths — the same loud death-for-respawn class as the response
        side (:func:`_die_for_pin_mismatch` / :func:`_die_for_probe_failure`):
        - wrong or absent id on a proven-alive probe answer -> the
          mismatch death;
        - no verifiable answer at all (connect refusal, protocol garbage,
          stall past ``PIN_PROBE_TIMEOUT_S``) -> the honestly distinct
          plane-down death.

        The probe phase is bounded: the socket is armed with the probe
        budget for the gate and un-armed again for the data phase (SSE and
        long tool-call streams must never be cut by an idle-read timer).
        """
        try:
            conn.connect()  # bounded by CONNECT_TIMEOUT_S
        except OSError as exc:
            _die_for_probe_failure(exc.strerror or repr(exc))
        sock = conn.sock
        if sock is None:  # pragma: no cover - connect() above just set it
            _die_for_probe_failure("no socket after connect")
        sock.settimeout(PIN_PROBE_TIMEOUT_S)
        status, actual, error = _send_instance_probe(conn)
        if status is None:
            _die_for_probe_failure(error)
        if actual != expected:
            _die_for_pin_mismatch(expected, actual)
        if conn.sock is None:
            # Cascade round 3 (Security F-1 residual + Design D1): the probe
            # answer forced `Connection: close` — http.client closed the
            # VERIFIED socket and the credentialed request would auto-open
            # an UNGATED one. Honest death: the token never moves to a
            # socket whose peer was not identity-verified.
            _die_for_probe_failure(
                "identity probe connection closed (Connection: close) — "
                "the credential request would open an ungated socket"
            )
        sock.settimeout(None)

    def _upstream(
        self, method: str, path: str, body: bytes, token: bytes
    ) -> http.client.HTTPResponse | None:
        """One upstream connection per request (loopback connect is ~free).

        F-1 (ADR-0058 §5 fix round 2): with the pin set the connection is
        identity-gated FIRST (:meth:`_gate_upstream_identity`) — the
        Bearer token is written only to a socket whose peer just proved
        the pinned identity over the credential-free probe. The
        credentialed request reuses that verified socket: TCP binds a
        connection terminally to its peer process, so no identity swap
        window exists on it. A probe answer that tears the verified
        socket (``Connection: close`` or unframable) dies at the gate
        itself (cascade round 3 — the conn.sock check): the credential
        request never auto-opens an ungated re-connect. What remains
        documented is the per-response backstop
        (:meth:`_verify_pinned_response`): any upstream answer arriving
        past the gate is re-verified, and a foreign one kills the
        injector the moment it arrives. The pinned core keeps its
        connections alive, so in practice the verified socket is reused.
        """
        conn = _UpstreamConnection(CFG.up_host, CFG.up_port, timeout=CONNECT_TIMEOUT_S)
        expected = CFG.expected_instance_id
        if expected is not None:
            self._gate_upstream_identity(conn, expected)
        headers: dict[str, str] = {}
        for key, value in self.headers.items():
            lk = key.lower()
            if lk in HOP_BY_HOP or lk in ("authorization", "host"):
                continue  # strip client auth (T5') and re-derive Host
            headers[key] = value
        headers["Host"] = f"{CFG.up_host}:{CFG.up_port}"
        headers["Authorization"] = "Bearer " + token.decode("utf-8", "replace")
        try:
            conn.request(method, path, body=body if body else None, headers=headers)
            return conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            LOG.error("upstream %s:%d failed: %r", CFG.up_host, CFG.up_port, exc)
            with contextlib.suppress(OSError):
                self._send_json(502, {"detail": "upstream error"})
            return None

    def _stream_response(self, resp: http.client.HTTPResponse, method: str) -> None:
        """Chunk-by-chunk passthrough with flush. Buffering SSE is a functional
        defect by contract: http.client's resp.read(n) accumulates across
        chunk boundaries, so chunked upstreams are parsed manually below."""
        try:
            self.send_response(resp.status)
            for key, value in resp.getheaders():
                lk = key.lower()
                if (
                    lk in HOP_BY_HOP
                    or lk in ("content-length", "transfer-encoding")
                    or lk in RESTATE_HEADERS
                ):
                    continue
                self.send_header(key, value)
            if resp.status in (204, 304) or method == "HEAD":
                self.end_headers()
                return
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if resp.headers.get("Transfer-Encoding", "").lower() == "chunked":
                self._passthrough_chunked(resp)
            else:
                self._passthrough_plain(resp)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            LOG.info("client disconnected mid-stream")
        except OSError as exc:
            LOG.error("response stream failed: %s", exc.strerror or repr(exc))
        finally:
            with contextlib.suppress(Exception):  # best-effort close
                resp.close()

    def _emit(self, data: bytes) -> None:
        self.wfile.write(b"%X\r\n" % len(data) + data + b"\r\n")
        self.wfile.flush()

    def _passthrough_chunked(self, resp: http.client.HTTPResponse) -> None:
        """Manual chunked decoding: emit each upstream chunk the moment it
        arrives (an SSE event is one flush = one chunk = one client frame)."""
        fp = resp.fp
        while True:
            size_line = fp.readline(65552)
            if not size_line:
                return
            try:
                size = int(size_line.strip().split(b";", 1)[0], 16)
            except ValueError:
                LOG.error("upstream chunk framing broken, terminating stream")
                return
            if size == 0:
                for _ in range(8192):  # drain optional trailers
                    line = fp.readline(65552)
                    if line in (b"\r\n", b"\n", b""):
                        break
                return
            remaining = size
            while remaining > 0:
                data = fp.read(min(remaining, 65536))
                if not data:
                    return
                remaining -= len(data)
                self._emit(data)
            fp.read(2)  # CRLF terminating the chunk data

    def _passthrough_plain(self, resp: http.client.HTTPResponse) -> None:
        """Content-Length bodies: read EXACTLY length bytes per-arrival
        (never wait for EOF - keep-alive upstreams never send one).
        No Content-Length: read until EOF (legacy close-delimited)."""
        fp = resp.fp
        cl_header = resp.headers.get("Content-Length")
        if cl_header is None:
            while True:
                data = fp.read1(65536)
                if not data:
                    return
                self._emit(data)
            return
        try:
            remaining = int(cl_header)
        except ValueError:
            return
        while remaining > 0:
            data = fp.read1(min(remaining, 65536))
            if not data:
                return
            remaining -= len(data)
            self._emit(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8789)
    parser.add_argument("--upstream-host", default="127.0.0.1")
    parser.add_argument("--upstream-port", type=int, default=8787)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--secret-file", required=True)
    parser.add_argument(
        "--allow-path",
        action="append",
        default=[],
        help="allowed upstream path (default /mcp, repeatable)",
    )
    parser.add_argument(
        "--no-sse-get",
        action="store_true",
        help="answer 405 to GET on MCP path (POST-only fallback)",
    )
    parser.add_argument("--max-body-bytes", type=int, default=2 * 1024 * 1024)
    parser.add_argument("--max-conns", type=int, default=64)
    parser.add_argument("--rate-max", type=int, default=100)
    parser.add_argument("--rate-window-sec", type=float, default=10.0)
    parser.add_argument(
        "--expected-instance-id",
        default=None,
        help=(
            "refuse to serve unless the upstream answers with this "
            f"{INSTANCE_HEADER} (env {EXPECTED_INSTANCE_ENV}; unset = "
            "pinning OFF, operator opt-out)"
        ),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )

    CFG.listen_host, CFG.listen_port = args.listen_host, args.port
    CFG.up_host, CFG.up_port = args.upstream_host, args.upstream_port
    CFG.token_file, CFG.secret_file = args.token_file, args.secret_file
    CFG.allowed_paths = tuple(
        (p if p == "/" else p.rstrip("/")) for p in (args.allow_path or ["/mcp"])
    )
    CFG.no_sse_get = args.no_sse_get
    CFG.max_body = args.max_body_bytes
    CFG.rate_max, CFG.rate_window = args.rate_max, args.rate_window_sec
    CFG.rate_events = deque()
    CFG.rate_lock = threading.Lock()
    CFG.conn_sem = threading.BoundedSemaphore(args.max_conns)
    CFG.expected_instance_id = _resolve_expected_instance_id(args.expected_instance_id)
    CFG.started = time.monotonic()

    if CFG.listen_host != "127.0.0.1":
        LOG.error("refusing to start: listen host must be the IPv4 literal 127.0.0.1")
        return 2

    for path, what in ((CFG.token_file, "token"), (CFG.secret_file, "secret")):
        err = _strict_file_check(path, what)
        if err:
            LOG.error("refusing to start: %s", err)
            return 2

    # ADR-0058 §5 (Now-P0f): verify the upstream identity BEFORE the socket
    # binds — the injector must never listen while pointed at a foreign core.
    refusal = _verify_upstream_pin()
    if refusal is not None:
        return refusal

    server = ThreadingHTTPServer((CFG.listen_host, CFG.listen_port), InjectorHandler)
    server.daemon_threads = True

    def _graceful(signum: int, _frame: object) -> None:
        LOG.info("signal %d, shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _graceful)
    signal.signal(signal.SIGINT, _graceful)

    LOG.info(
        "listening %s:%d -> upstream %s:%d paths=%s token=%s (0600 ok) sse_get=%s",
        CFG.listen_host,
        CFG.listen_port,
        CFG.up_host,
        CFG.up_port,
        ",".join(CFG.allowed_paths),
        CFG.token_file,
        "enabled" if not CFG.no_sse_get else "disabled",
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
