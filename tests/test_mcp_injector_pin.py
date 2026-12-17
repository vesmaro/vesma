"""ADR-0058 §5 (Now-P0f) ship-gates: the injector upstream instance pin.

The 2026-12-17 port-war incident class (CWE-441 confused deputy): the
proxy silently forwarded traffic to a foreign core. These tests pin the
startup gate against a dummy upstream emitting a configurable
``X-Vesma-Instance-Id`` — the four outcome classes:

- **match** — pin set, upstream answers /health with the SAME id
  -> one INFO «pinned to instance <id>», serves;
- **mismatch** — pin set, a different id (or none at all: a foreign,
  non-vesma holder never sends the header) -> loud exit 2 carrying both
  ids, reason-free (no credential values);
- **absent** — pin unset -> WARNING «pinning OFF (operator opt-out)»
  plus the discovered id, serves with proxy behavior unchanged;
- **down** — pin set, upstream unreachable (refused) or stalled (past
  the 5s probe budget) -> loud exit 2, honestly distinct «plane down»
  wording, never labeled a mismatch.

The fix wave adds the MID-FLIGHT leg (cascade P2): the pin is re-checked
on every upstream answer — an identity change mid-session (id swapped or
header gone) kills the injector loudly before any foreign byte reaches
the client, while opt-out mode stays unchanged.

Fix round 2 (cascade F-1) moves the first check BEFORE the credential:
every fresh upstream connection is gated by a credential-free /health
probe (mismatch / absent / unverifiable = the same loud deaths), and the
credentialed request rides the verified socket. The byte-level pins live
in tests/test_mcp_injector_probe_gate.py; the match test below mirrors
the no-credential pin onto the mid-flight gate probe.

Drift pins alongside: the probe is the injector's OWN outbound request
(never through the client path-allowlist, never carrying Authorization);
without a pin a down plane still serves (opt-out must not change proxy
behavior); and the bare-python3 fallback literal of INSTANCE_HEADER
stays equal to the canonical constant from vesma.service.instance.
"""

from __future__ import annotations

import contextlib
import dataclasses
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from vesma.mcp_injector import (
    EXPECTED_INSTANCE_ENV,
    INSTANCE_HEADER,
    PIN_PROBE_PATH,
    PIN_PROBE_TIMEOUT_S,
)
from vesma.service.instance import INSTANCE_HEADER as CANONICAL_INSTANCE_HEADER

TOKEN_A = b"core-token-pin-aaaa"
SECRET = b"listener-secret-pin-3333"
AUTH = {"Authorization": "Bearer " + SECRET.decode()}
INSTANCE_A = "pin-target-aaaa"
INSTANCE_B = "foreign-core-bbbb"


# ── dummy upstream with a configurable instance identity ─────────────────


@dataclasses.dataclass
class _ProbeRequest:
    method: str
    path: str
    header_names: tuple[str, ...]


@dataclasses.dataclass
class _UpstreamState:
    port: int = 0
    instance_id: str | None = INSTANCE_A  # None = foreign holder: no header
    health_requests: list[_ProbeRequest] = dataclasses.field(default_factory=list)
    lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)


class _PinUpstreamServer(ThreadingHTTPServer):
    state: _UpstreamState


class _PinUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 3

    def _health(self) -> None:
        state = self.server.state
        with state.lock:
            state.health_requests.append(
                _ProbeRequest(
                    self.command,
                    self.path,
                    tuple(k.lower() for k in self.headers),
                )
            )
        body = b'{"ok":true}'
        self.send_response(200)
        if state.instance_id is not None:
            self.send_header(INSTANCE_HEADER, state.instance_id)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _mcp(self) -> None:
        state = self.server.state
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length:
            self.rfile.read(length)
        body = b'{"jsonrpc":"2.0","id":1}'
        self.send_response(200)
        # The real core names its instance on EVERY response (the API
        # middleware attaches the header unconditionally) — the dummy
        # mirrors that, or every pinned forward would be mismatch-class.
        if state.instance_id is not None:
            self.send_header(INSTANCE_HEADER, state.instance_id)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._health() if self.path == PIN_PROBE_PATH else self._mcp()

    def do_POST(self) -> None:
        self._health() if self.path == PIN_PROBE_PATH else self._mcp()

    def log_message(self, fmt: str, *args: object) -> None:
        pass


@pytest.fixture()
def pin_upstream() -> Iterator[_UpstreamState]:
    server = _PinUpstreamServer(("127.0.0.1", 0), _PinUpstreamHandler)
    server.state = _UpstreamState()
    server.state.port = server.server_address[1]
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.state
    server.shutdown()
    server.server_close()


# ── injector process plumbing ─────────────────────────────────────────────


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
    # Deterministic: the pin env var never leaks in from the pytest session.
    env = dict(os.environ)
    env.pop(EXPECTED_INSTANCE_ENV, None)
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


def _launch_ready(
    upstream_port: int, token: Path, secret: Path, *extra: str, env: dict[str, str] | None = None
) -> tuple[subprocess.Popen[bytes], int]:
    """Start the injector and wait until its /healthz answers 200."""
    port = _free_port()
    proc = _spawn(port, upstream_port, token, secret, *extra, env=env)
    _await_healthz(proc, port)
    return proc, port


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


def _post(port: int, path: str, headers: dict[str, str], body: bytes = b"{}") -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _stop_and_stderr(proc: subprocess.Popen[bytes]) -> tuple[int, str]:
    """Terminate a running injector; return (returncode, stderr text)."""
    proc.terminate()
    proc.wait(timeout=10)
    stderr = (proc.stderr.read() if proc.stderr else b"").decode()
    return proc.returncode, stderr


def _wait_exit(proc: subprocess.Popen[bytes]) -> tuple[int, str]:
    """Wait for a startup refusal; return (returncode, stderr text)."""
    _, stderr = proc.communicate(timeout=15)
    return proc.returncode, stderr.decode()


# ── outcome 1: match ──────────────────────────────────────────────────────


def test_pin_match_one_info_line_and_serves(pin_upstream: _UpstreamState, tmp_path: Path) -> None:
    token, secret = _cred_files(tmp_path)
    proc, port = _launch_ready(
        pin_upstream.port, token, secret, "--expected-instance-id", INSTANCE_A
    )
    try:
        status, body = _post(port, "/mcp", AUTH)
        assert status == 200
        assert json.loads(body)["id"] == 1
    finally:
        rc, stderr = _stop_and_stderr(proc)
    assert "pinned to instance pin-target-aaaa" in stderr
    assert stderr.count("pinned to instance") == 1  # exactly one INFO line
    assert rc == 0  # SIGTERM graceful stop
    # the startup probe AND the forward's connection gate both reached the
    # upstream unauthenticated — F-1 fix round: the credentialed request
    # rides the connection only after its credential-free probe verified it
    startup_probe, gate_probe = pin_upstream.health_requests
    for probe in (startup_probe, gate_probe):
        assert (probe.method, probe.path) == ("GET", PIN_PROBE_PATH)
        assert "authorization" not in probe.header_names


# ── outcome 2: mismatch ───────────────────────────────────────────────────


def test_pin_mismatch_loud_exit_2_reason_free(pin_upstream: _UpstreamState, tmp_path: Path) -> None:
    token, secret = _cred_files(tmp_path)
    pin_upstream.instance_id = INSTANCE_B
    proc = _spawn(
        _free_port(), pin_upstream.port, token, secret, "--expected-instance-id", INSTANCE_A
    )
    rc, stderr = _wait_exit(proc)
    assert rc == 2, stderr
    assert "upstream instance mismatch" in stderr
    assert INSTANCE_A in stderr  # expected id named
    assert INSTANCE_B in stderr  # actual id named
    assert "vesma service status --all" in stderr  # the operator hint
    assert "ADR-0058" in stderr
    # reason-free: no credential values anywhere in the diagnosis
    assert TOKEN_A.decode() not in stderr
    assert SECRET.decode() not in stderr
    assert "Bearer" not in stderr.replace(INSTANCE_A, "").replace(INSTANCE_B, "")
    # one probe, then the loud death — no retry loop
    assert len(pin_upstream.health_requests) == 1


def test_pin_mismatch_header_absent_foreign_holder(
    pin_upstream: _UpstreamState, tmp_path: Path
) -> None:
    """A non-vesma holder on the endpoint sends no instance header at all."""
    token, secret = _cred_files(tmp_path)
    pin_upstream.instance_id = None
    proc = _spawn(
        _free_port(), pin_upstream.port, token, secret, "--expected-instance-id", INSTANCE_A
    )
    rc, stderr = _wait_exit(proc)
    assert rc == 2, stderr
    assert "upstream instance mismatch" in stderr
    assert "actual: <absent>" in stderr


# ── outcome 3: pin absent (operator opt-out) ──────────────────────────────


def test_pin_absent_optout_warns_and_proxy_behavior_unchanged(
    pin_upstream: _UpstreamState, tmp_path: Path
) -> None:
    token, secret = _cred_files(tmp_path)
    proc, port = _launch_ready(pin_upstream.port, token, secret)
    try:
        # the proxy surface is exactly as before the pin existed
        assert _post(port, "/mcp", AUTH)[0] == 200
        status, body = _post(port, "/health", AUTH)  # not in the allowlist
        assert status == 404
        assert json.loads(body) == {"detail": "not found"}
        status, body = _post(port, "/mcp", {"Authorization": "Bearer wrong"})
        assert status == 403
        assert json.loads(body) == {"detail": "denied"}  # reason-free
    finally:
        rc, stderr = _stop_and_stderr(proc)
    assert "pinning OFF (operator opt-out)" in stderr
    assert "upstream instance id: pin-target-aaaa" in stderr  # discovered id
    assert rc == 0
    # every /health hit at the upstream was the injector's OWN probe: the
    # client 404 above never traveled (the allowlist still excludes it)
    assert len(pin_upstream.health_requests) == 1
    assert "authorization" not in pin_upstream.health_requests[0].header_names


def test_pin_absent_plane_down_still_serves(tmp_path: Path) -> None:
    """Opt-out must not turn a down plane into a startup refusal."""
    token, secret = _cred_files(tmp_path)
    dead_port = _free_port()  # nothing listens there
    proc, port = _launch_ready(dead_port, token, secret)
    try:
        # proxy behavior on a down upstream is the pre-existing 502 class
        assert _post(port, "/mcp", AUTH)[0] == 502
    finally:
        rc, stderr = _stop_and_stderr(proc)
    assert "pinning OFF (operator opt-out)" in stderr
    assert "could not discover upstream instance id" in stderr
    assert rc == 0


# ── outcome 4: plane down with a pin ──────────────────────────────────────


@pytest.mark.parametrize("leg", ["refused", "stalled"])
def test_pin_down_loud_exit_2_plane_down_not_mismatch(
    pin_upstream: _UpstreamState, tmp_path: Path, leg: str
) -> None:
    token, secret = _cred_files(tmp_path)
    holder: socket.socket | None = None
    stop = threading.Event()
    if leg == "refused":
        upstream_port = _free_port()  # nothing listens -> instant refusal
    else:
        # a listener that accepts but never answers -> the 5s probe budget
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(8)
        upstream_port = int(holder.getsockname()[1])

        def _accept_and_hold() -> None:
            holder.settimeout(0.2)  # type: ignore[union-attr]
            held: list[socket.socket] = []
            while not stop.is_set():
                try:
                    held.append(holder.accept()[0])  # type: ignore[union-attr]
                except OSError:
                    continue
            for conn in held:
                with contextlib.suppress(OSError):
                    conn.close()

        threading.Thread(target=_accept_and_hold, daemon=True).start()

    started = time.monotonic()
    try:
        proc = _spawn(
            _free_port(), upstream_port, token, secret, "--expected-instance-id", INSTANCE_A
        )
        rc, stderr = _wait_exit(proc)
    finally:
        stop.set()
        if holder is not None:
            holder.close()
    elapsed = time.monotonic() - started
    assert rc == 2, stderr
    assert "upstream plane down" in stderr
    assert "cannot be verified" in stderr
    assert "vesma service status --all" in stderr
    assert "mismatch" not in stderr  # honestly distinct from a mismatch
    if leg == "stalled":
        # the probe honored its budget instead of hanging forever (lower
        # bound kept loose against wall-clock scheduling flakes)
        assert PIN_PROBE_TIMEOUT_S - 2.0 <= elapsed < 15


# ── mid-flight re-verification (fix wave, cascade P2) ────────────────────


@pytest.mark.parametrize("foreign_id", [INSTANCE_B, None])
def test_pin_core_moves_midflight_dies_loud_and_does_not_forward(
    pin_upstream: _UpstreamState, tmp_path: Path, foreign_id: str | None
) -> None:
    """The startup probe passed, then the endpoint's identity changed
    mid-session (the core moved / a foreign holder took the endpoint):
    the very next forward dies loudly — the client never receives foreign
    bytes, and the unit respawns into the startup gate. An ABSENT header
    on a proven-alive answer is mismatch-class too (the real core names
    its instance on every response)."""
    token, secret = _cred_files(tmp_path)
    proc, port = _launch_ready(
        pin_upstream.port, token, secret, "--expected-instance-id", INSTANCE_A
    )
    try:
        assert _post(port, "/mcp", AUTH)[0] == 200  # pinned, serving
        pin_upstream.instance_id = foreign_id  # the move happens mid-session
        with pytest.raises((OSError, http.client.HTTPException)):
            _post(port, "/mcp", AUTH)  # nothing forwarded: the socket dies
    finally:
        rc, stderr = _stop_and_stderr(proc)
    assert rc == 2, stderr
    assert "upstream instance mismatch" in stderr
    assert "mid-flight" in stderr
    assert "exiting for unit respawn" in stderr
    assert INSTANCE_A in stderr  # expected id named
    if foreign_id is None:
        assert "<absent>" in stderr
    else:
        assert foreign_id in stderr  # actual id named
    assert "ADR-0058" in stderr  # the operator hint
    # reason-free: no credential values anywhere in the FATAL diagnosis
    assert TOKEN_A.decode() not in stderr
    assert SECRET.decode() not in stderr


def test_pin_optout_id_change_midflight_still_serves(
    pin_upstream: _UpstreamState, tmp_path: Path
) -> None:
    """Opt-out mode: proxy behavior is unchanged even when the endpoint's
    identity changes mid-session (no pin — no mid-flight gate)."""
    token, secret = _cred_files(tmp_path)
    proc, port = _launch_ready(pin_upstream.port, token, secret)
    try:
        assert _post(port, "/mcp", AUTH)[0] == 200
        pin_upstream.instance_id = INSTANCE_B
        assert _post(port, "/mcp", AUTH)[0] == 200
    finally:
        rc, stderr = _stop_and_stderr(proc)
    assert rc == 0
    assert "pinning OFF (operator opt-out)" in stderr
    assert "mismatch" not in stderr


# ── env form and precedence ───────────────────────────────────────────────


def test_pin_via_env_var(pin_upstream: _UpstreamState, tmp_path: Path) -> None:
    token, secret = _cred_files(tmp_path)
    pin_upstream.instance_id = INSTANCE_B
    proc, _port = _launch_ready(
        pin_upstream.port,
        token,
        secret,
        env=_base_env({EXPECTED_INSTANCE_ENV: INSTANCE_B}),
    )
    _, stderr = _stop_and_stderr(proc)
    assert "pinned to instance foreign-core-bbbb" in stderr


def test_cli_flag_wins_over_env(pin_upstream: _UpstreamState, tmp_path: Path) -> None:
    """CLI pin matches, env pin does not: the run must serve (CLI wins)."""
    token, secret = _cred_files(tmp_path)
    pin_upstream.instance_id = INSTANCE_B
    proc, _port = _launch_ready(
        pin_upstream.port,
        token,
        secret,
        "--expected-instance-id",
        INSTANCE_B,
        env=_base_env({EXPECTED_INSTANCE_ENV: INSTANCE_A}),  # would refuse
    )
    _, stderr = _stop_and_stderr(proc)
    assert "pinned to instance foreign-core-bbbb" in stderr
    assert "mismatch" not in stderr


# ── standalone-copy drift pins ────────────────────────────────────────────


def test_instance_header_constant_is_canonical() -> None:
    """Venv path: the injector carries the canonical constant, not a copy."""
    assert INSTANCE_HEADER == CANONICAL_INSTANCE_HEADER


def test_fallback_literal_matches_canonical_when_service_unimportable() -> None:
    """Bare-python3 artifact mode: with vesma.service unimportable the
    fallback literal must still equal the canonical header — the pin gate
    stays correct on a standalone copy (drift would silently retarget the
    probe to a header the core no longer sends)."""
    code = (
        "import sys;"
        "sys.modules['vesma.service'] = None;"  # None -> ImportError on import
        "import vesma.mcp_injector as m;"
        "print(m.INSTANCE_HEADER)"
    )
    out = subprocess.run(  # nosec B603 - fixed argv, repo venv interpreter
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert out.stdout.strip() == CANONICAL_INSTANCE_HEADER
