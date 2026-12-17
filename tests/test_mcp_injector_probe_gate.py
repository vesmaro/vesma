"""ADR-0058 §5 fix round 2 (cascade F-1): the credential-free connection
identity gate that precedes every credentialed byte on a fresh upstream
connection.

The response-side re-verification (cascade P2) checks the pin only after
the upstream ANSWERED — in a mid-flight port capture the first forward
had already delivered the Bearer token (24h TTL) to the foreign holder
before any answer could be disbelieved. The fix: on a pinned fresh
connection a ``GET /health`` probe WITHOUT Authorization travels first on
that very connection; only a verified identity lets the credentialed
request onto the same socket (TCP binds a connection terminally to its
peer process, so the verified socket has no swap window).

The pins here, byte-level where it matters:

- **F-1 regression** (the Security leg's mandate): a fake upstream
  answering with a FOREIGN id records every received socket byte — after
  the loud death not ONE byte of ``Authorization`` may have reached it:
  the credential-free gate probe is the only traffic that ever travels;
- **mirror of the startup probe pin**: the mid-flight gate probe carries
  no Authorization, precedes the credentialed request, and runs exactly
  once per connection (the 401-retry's fresh connection is gated too);
- **plane down mid-flight**: an unverifiable plane is the honest
  plane-down death, never labeled a mismatch;
- **stalled holder**: the mid-flight probe honors the probe budget — the
  gate must not wedge the handler thread on an unbounded read;
- **opt-out unchanged**: without a pin no mid-flight gate exists at all.
"""

from __future__ import annotations

import contextlib
import dataclasses
import http.client
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from vesma.mcp_injector import (
    EXPECTED_INSTANCE_ENV,
    INSTANCE_HEADER,
    PIN_PROBE_PATH,
    PIN_PROBE_TIMEOUT_S,
)

TOKEN_A = b"core-token-gate-aaaa"
TOKEN_B = b"core-token-gate-bbbb"
SECRET = b"listener-secret-gate-3333"
AUTH = {"Authorization": "Bearer " + SECRET.decode()}
INSTANCE_A = "gate-target-aaaa"
INSTANCE_B = "foreign-core-bbbb"


# ── recording scripted upstream (probes recorded, never scripted) ────────


@dataclasses.dataclass
class _Action:
    """One scripted upstream response; ``rotate`` drives the 401-retry path."""

    status: int = 200
    body: bytes = b'{"jsonrpc":"2.0","id":1}'
    rotate: tuple[str, bytes] | None = None  # atomic token-file rewrite on hit


@dataclasses.dataclass
class _SeenRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


class _GateUpstreamState:
    def __init__(self) -> None:
        self.port = 0
        self.instance_id: str | None = INSTANCE_A
        self.requests: list[_SeenRequest] = []
        self.script: list[_Action] = []
        self.default = _Action()
        self.probe_connection_close = False  # answer gate probes with Connection: close
        self.lock = threading.Lock()


class _GateUpstreamServer(ThreadingHTTPServer):
    state: _GateUpstreamState


class _GateUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 3

    def _respond(self, action: _Action) -> None:
        state = self.server.state
        self.send_response(action.status)
        # the real core names its instance on EVERY response (api middleware)
        if state.instance_id is not None:
            self.send_header(INSTANCE_HEADER, state.instance_id)
        if state.probe_connection_close and self.path.split("?", 1)[0] == PIN_PROBE_PATH:
            # the round-4 scenario: a well-meaning close-happy upstream
            # answers the probe with the VALID id but tears the connection
            self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(action.body)))
        self.end_headers()
        self.wfile.write(action.body)

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length else b""
        req = _SeenRequest(
            self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body
        )
        with self.server.state.lock:
            self.server.state.requests.append(req)
            if self.path.split("?", 1)[0] == PIN_PROBE_PATH:
                action = None  # gate probes are recorded but consume no script
            else:
                state = self.server.state
                action = state.script.pop(0) if state.script else state.default
        if action is None:
            self._respond(_Action())
            return
        if action.rotate is not None:
            path, data = action.rotate
            tmp = Path(f"{path}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        self._respond(action)

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def log_message(self, fmt: str, *args: object) -> None:
        pass


class _GateUpstream:
    """Recording scripted upstream on an explicit (or ephemeral) port.

    Every request — the gate probes included — lands in ``requests`` in
    arrival order; every response names the instance. ``stop()`` frees the
    port so a foreign holder can take it over (the mid-flight capture).
    """

    def __init__(self, port: int = 0, instance_id: str | None = INSTANCE_A) -> None:
        self.state = _GateUpstreamState()
        self.state.instance_id = instance_id
        self._server = _GateUpstreamServer(("127.0.0.1", port), _GateUpstreamHandler)
        self._server.state = self.state
        self.state.port = int(self._server.server_address[1])
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


# ── foreign holder: raw byte capture ──────────────────────────────────────


@dataclasses.dataclass
class _ForeignSeen:
    method: str
    path: str


class _ForeignHolder:
    """Raw-TCP fake holder for the mid-flight capture scenario: records
    EVERY received byte verbatim, parses each complete request, and answers
    with a canned 200 carrying a FOREIGN instance id (or none). This is
    the socket the F-1 byte assertion runs against."""

    def __init__(self, port: int, instance_id: str | None) -> None:
        self.instance_id = instance_id
        self.raw = bytearray()
        self.requests: list[_ForeignSeen] = []
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", port))
        self._sock.listen(8)
        self.port = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            threading.Thread(target=self._talk, args=(conn,), daemon=True).start()

    def _talk(self, conn: socket.socket) -> None:
        conn.settimeout(10)
        buf = bytearray()
        while True:
            try:
                chunk = conn.recv(65536)
            except OSError:
                return
            if not chunk:
                return
            with self.lock:
                self.raw.extend(chunk)
            buf.extend(chunk)
            while True:  # peel complete requests off the buffer
                head_end = buf.find(b"\r\n\r\n")
                if head_end < 0:
                    break
                lines = bytes(buf[:head_end]).split(b"\r\n")
                method, path, _version = lines[0].split(b" ", 2)
                length = 0
                for line in lines[1:]:
                    name, _, value = line.partition(b":")
                    if name.strip().lower() == b"content-length":
                        length = int(value.strip() or b"0")
                total = head_end + 4 + length
                if len(buf) < total:
                    break  # body not fully arrived yet
                del buf[:total]
                with self.lock:
                    self.requests.append(
                        _ForeignSeen(method.decode("latin-1"), path.decode("latin-1"))
                    )
                self._respond(conn)

    def _respond(self, conn: socket.socket) -> None:
        payload = b'{"ok":true}'
        head = b"HTTP/1.1 200 OK\r\n"
        if self.instance_id is not None:
            head += f"{INSTANCE_HEADER}: {self.instance_id}\r\n".encode()
        head += b"Content-Type: application/json\r\n"
        head += f"Content-Length: {len(payload)}\r\n\r\n".encode()
        with contextlib.suppress(OSError):
            conn.sendall(head + payload)

    def captured(self) -> bytes:
        with self.lock:
            return bytes(self.raw)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        with contextlib.suppress(OSError):
            self._sock.close()


class _StallHolder:
    """Accepts connections and never answers — the stalled foreign holder
    (the mid-flight twin of the startup suite's stalled leg)."""

    def __init__(self, port: int) -> None:
        self._stop = threading.Event()
        self._held: list[socket.socket] = []
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", port))
        self._sock.listen(8)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            self._held.append(conn)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        for conn in self._held:
            with contextlib.suppress(OSError):
                conn.close()
        with contextlib.suppress(OSError):
            self._sock.close()


# ── injector process plumbing (mirror of the pin suite) ──────────────────


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cred_files(tmp_path: Path) -> tuple[Path, Path]:
    token, secret = tmp_path / "token", tmp_path / "secret"
    token.write_bytes(TOKEN_A)
    secret.write_bytes(SECRET)
    token.chmod(0o600)
    secret.chmod(0o600)
    return token, secret


def _base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop(EXPECTED_INSTANCE_ENV, None)  # deterministic: never leak from pytest
    if extra:
        env.update(extra)
    return env


def _spawn(
    port: int,
    upstream_port: int,
    token: Path,
    secret: Path,
    *extra: str,
    env: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(  # nosec B603 - fixed argv, repo venv interpreter
        [
            sys.executable,
            "-m",
            "vesma.mcp_injector",
            "--port",
            str(port),
            "--upstream-port",
            str(upstream_port),
            "--token-file",
            str(token),
            "--secret-file",
            str(secret),
            *extra,
        ],
        stderr=subprocess.PIPE,
        env=env or _base_env(),
    )


def _await_healthz(proc: subprocess.Popen[bytes], port: int) -> None:
    for _ in range(100):
        if proc.poll() is not None:
            stderr = (proc.stderr.read() if proc.stderr else b"").decode()
            raise AssertionError(f"injector exited early rc={proc.returncode}: {stderr}")
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", "/healthz")
            if conn.getresponse().status == 200:
                return
        except OSError:
            pass
        finally:
            if conn is not None:
                conn.close()
        time.sleep(0.05)
    proc.terminate()
    proc.wait(timeout=10)
    raise AssertionError("injector never became ready")


def _launch_ready(
    upstream_port: int, token: Path, secret: Path, *extra: str, env: dict[str, str] | None = None
) -> tuple[subprocess.Popen[bytes], int]:
    port = _free_port()
    proc = _spawn(port, upstream_port, token, secret, *extra, env=env)
    _await_healthz(proc, port)
    return proc, port


def _post(port: int, path: str, headers: dict[str, str], body: bytes = b"{}") -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _stop_and_stderr(proc: subprocess.Popen[bytes]) -> tuple[int, str]:
    proc.terminate()
    proc.wait(timeout=10)
    stderr = (proc.stderr.read() if proc.stderr else b"").decode()
    return proc.returncode, stderr


def _wait_death(proc: subprocess.Popen[bytes]) -> tuple[int, str]:
    """Wait for the loud mid-flight death; return (returncode, stderr)."""
    _, stderr = proc.communicate(timeout=15)
    return proc.returncode, stderr.decode()


# ── F-1: the foreign capture receives zero credential bytes ──────────────


def test_foreign_capture_receives_zero_authorization_bytes(tmp_path: Path) -> None:
    """THE F-1 regression pin (Security leg mandate): the honest core goes
    away mid-session and a foreign holder takes its port; the very next
    forward must die at the connection gate — and the foreign holder's
    byte record must show the gate probe and NOTHING else: not one byte of
    ``Authorization``, no Bearer, no proxied request, before the process
    death."""
    token, secret = _cred_files(tmp_path)
    port = _free_port()
    honest = _GateUpstream(port, INSTANCE_A)
    proc, listen_port = _launch_ready(port, token, secret, "--expected-instance-id", INSTANCE_A)
    try:
        assert _post(listen_port, "/mcp", AUTH)[0] == 200  # pinned and serving
    finally:
        honest.stop()  # the core goes away; its port is up for grabs
    foreign = _ForeignHolder(port, INSTANCE_B)  # ...and a foreign holder takes it
    try:
        with pytest.raises((OSError, http.client.HTTPException)):
            _post(listen_port, "/mcp", AUTH)  # the capture happens now
        rc, stderr = _wait_death(proc)
    finally:
        foreign.stop()
    assert rc == 2, stderr
    assert "upstream instance mismatch" in stderr
    assert "mid-flight" in stderr
    assert "exiting for unit respawn" in stderr
    assert TOKEN_A.decode() not in stderr  # reason-free diagnosis
    assert SECRET.decode() not in stderr
    captured = foreign.captured()
    assert b"GET /health" in captured  # the gate probe reached the holder
    assert b"authorization" not in captured.lower()  # F-1: zero credential bytes
    assert b"bearer" not in captured.lower()
    assert b"POST /mcp" not in captured  # no proxied request traveled either
    (seen,) = foreign.requests  # exactly one request: the gate probe
    assert (seen.method, seen.path) == ("GET", PIN_PROBE_PATH)


# ── the gate precedes the credential, once per connection ────────────────


def test_gate_probe_precedes_credentialed_request(tmp_path: Path) -> None:
    """Success path: startup probe, then the forward's gate probe, then —
    and only then — the credentialed request. The mid-flight probe is the
    mirror of the startup pin (no Authorization) and runs exactly ONCE per
    connection, not once per send."""
    token, secret = _cred_files(tmp_path)
    upstream = _GateUpstream()
    proc, listen_port = _launch_ready(
        upstream.state.port, token, secret, "--expected-instance-id", INSTANCE_A
    )
    try:
        assert _post(listen_port, "/mcp", AUTH)[0] == 200
    finally:
        rc, _stderr = _stop_and_stderr(proc)
        upstream.stop()
    assert rc == 0
    startup, gate, proxied = upstream.state.requests
    assert (startup.method, startup.path) == ("GET", PIN_PROBE_PATH)
    assert (gate.method, gate.path) == ("GET", PIN_PROBE_PATH)
    assert "authorization" not in startup.headers
    assert "authorization" not in gate.headers  # the mid-flight mirror pin
    assert proxied.path == "/mcp"
    assert proxied.headers["authorization"] == f"Bearer {TOKEN_A.decode()}"
    assert len(upstream.state.requests) == 3  # one gate probe per connection


def test_retry_connection_is_gated_before_the_fresh_token(tmp_path: Path) -> None:
    """The 401-retry opens a NEW upstream connection — the fresh token may
    only travel after THAT connection's own credential-free gate probe
    verified the identity."""
    token, secret = _cred_files(tmp_path)
    upstream = _GateUpstream()
    upstream.state.script = [
        _Action(status=401, rotate=(str(token), TOKEN_B)),
        _Action(status=200),
    ]
    proc, listen_port = _launch_ready(
        upstream.state.port, token, secret, "--expected-instance-id", INSTANCE_A
    )
    try:
        assert _post(listen_port, "/mcp", AUTH)[0] == 200  # after the retry
    finally:
        rc, _stderr = _stop_and_stderr(proc)
        upstream.stop()
    assert rc == 0
    startup, gate1, first, gate2, second = upstream.state.requests
    for probe in (startup, gate1, gate2):
        assert (probe.method, probe.path) == ("GET", PIN_PROBE_PATH)
        assert "authorization" not in probe.headers
    assert first.headers["authorization"] == f"Bearer {TOKEN_A.decode()}"
    assert second.headers["authorization"] == f"Bearer {TOKEN_B.decode()}"
    assert len(upstream.state.requests) == 5  # 2 probes + 2 forwards + startup


# ── unverifiable plane mid-flight: honest plane-down death ───────────────


def test_gate_plane_down_midflight_dies_honest(tmp_path: Path) -> None:
    """The pinned plane goes away mid-session: the connection gate cannot
    verify anything and the injector dies into the respawn loop. The
    wording must stay honestly plane-down — never labeled a mismatch
    (mirrors the startup leg's distinction pin)."""
    token, secret = _cred_files(tmp_path)
    upstream = _GateUpstream()
    proc, listen_port = _launch_ready(
        upstream.state.port, token, secret, "--expected-instance-id", INSTANCE_A
    )
    try:
        assert _post(listen_port, "/mcp", AUTH)[0] == 200
    finally:
        upstream.stop()  # plane down mid-session
    with pytest.raises((OSError, http.client.HTTPException)):
        _post(listen_port, "/mcp", AUTH)
    rc, stderr = _wait_death(proc)
    assert rc == 2, stderr
    assert "identity probe failed mid-flight" in stderr
    assert "exiting for unit respawn" in stderr
    assert "mismatch" not in stderr  # honestly distinct from a mismatch
    assert TOKEN_A.decode() not in stderr
    assert SECRET.decode() not in stderr
    assert "ADR-0058" in stderr  # the operator hint


def test_gate_stalled_holder_dies_within_probe_budget(tmp_path: Path) -> None:
    """A stalled foreign holder (accepts, never answers) must not wedge
    the gate: the mid-flight probe honors the same budget as the startup
    probe and the injector dies instead of hanging the handler thread on
    an unbounded read."""
    token, secret = _cred_files(tmp_path)
    port = _free_port()
    honest = _GateUpstream(port, INSTANCE_A)
    proc, listen_port = _launch_ready(port, token, secret, "--expected-instance-id", INSTANCE_A)
    try:
        assert _post(listen_port, "/mcp", AUTH)[0] == 200
    finally:
        honest.stop()
    stall = _StallHolder(port)  # the foreign holder that accepts and stalls
    try:
        started = time.monotonic()
        with pytest.raises((OSError, http.client.HTTPException)):
            _post(listen_port, "/mcp", AUTH)
        elapsed = time.monotonic() - started
        rc, stderr = _wait_death(proc)
    finally:
        stall.stop()
    assert rc == 2, stderr
    assert "identity probe failed mid-flight" in stderr
    assert "mismatch" not in stderr
    # the probe honored its budget instead of wedging forever (lower bound
    # kept loose against wall-clock scheduling flakes, as in the startup leg)
    assert PIN_PROBE_TIMEOUT_S - 2.0 <= elapsed < 15


def test_probe_connection_close_dies_before_the_credentialed_request(
    tmp_path: Path,
) -> None:
    """Security F-1 residual (cascade round 3, pinned round 4): a probe
    answer may carry the VALID instance id AND ``Connection: close`` —
    http.client then closes the verified socket, and the credentialed
    request would auto-open an UNGATED one. The gate must die (exit 2)
    BEFORE the credential moves: the upstream records the probe and NO
    credentialed POST — the token never reaches a socket whose peer was
    not identity-verified on THAT socket."""
    token, secret = _cred_files(tmp_path)
    upstream = _GateUpstream()
    upstream.state.probe_connection_close = True
    proc, listen_port = _launch_ready(
        upstream.state.port, token, secret, "--expected-instance-id", INSTANCE_A
    )
    try:
        with pytest.raises((OSError, http.client.HTTPException)):
            _post(listen_port, "/mcp", AUTH)
        rc, stderr = _wait_death(proc)
    finally:
        upstream.stop()
    assert rc == 2, stderr
    assert "identity probe failed mid-flight" in stderr
    assert "Connection: close" in stderr  # the honest, distinct reason
    assert "exiting for unit respawn" in stderr
    assert "ADR-0058" in stderr  # the operator hint
    assert TOKEN_A.decode() not in stderr  # reason-free diagnosis
    assert SECRET.decode() not in stderr
    # the credential never traveled: probes only, zero proxied requests
    seen = [(r.method, r.path) for r in upstream.state.requests]
    assert ("GET", PIN_PROBE_PATH) in seen  # the gate probe ran…
    assert all(path != "/mcp" for _method, path in seen), seen  # …and died first


# ── opt-out: no mid-flight gate exists ────────────────────────────────────


def test_optout_mode_has_no_midflight_gate(tmp_path: Path) -> None:
    """Without a pin the proxy is unchanged by contract: two forwards over
    two connections produce NO mid-flight probe (the only /health hit is
    the startup probe), and an id change mid-session still serves."""
    token, secret = _cred_files(tmp_path)
    upstream = _GateUpstream()
    proc, listen_port = _launch_ready(upstream.state.port, token, secret)
    try:
        assert _post(listen_port, "/mcp", AUTH)[0] == 200
        upstream.state.instance_id = INSTANCE_B
        assert _post(listen_port, "/mcp", AUTH)[0] == 200  # opt-out still serves
    finally:
        rc, stderr = _stop_and_stderr(proc)
        upstream.stop()
    assert rc == 0
    assert "pinning OFF (operator opt-out)" in stderr
    assert "mismatch" not in stderr
    health = [r for r in upstream.state.requests if r.path == PIN_PROBE_PATH]
    assert len(health) == 1  # startup probe only: no per-forward gating
