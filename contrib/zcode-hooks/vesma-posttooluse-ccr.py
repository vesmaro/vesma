#!/usr/bin/env python3
"""zcode PostToolUse hook → vesma ``post_tool_call`` (CCR) — ADR-0053 B1.1.

Wired as a zcode user-config ``PostToolUse`` hook (matcher ``*``; see
``docs/en/admin/runbooks/zcode-codemode-wiring.md``). On every tool call
the hook runner pipes a JSON payload on stdin (``tool_name`` /
``tool_response`` / ``session_id`` / ``cwd`` — both snake_case and
camelCase spellings occur in live payloads). The wrapper:

1. POSTs ``POST /hooks/post_tool_call`` to the core REST API — the same
   ``dispatch_hook`` path as the ``vesma_hooks`` MCP tool — with
   ``auto_compress=true`` and the raw tool output as ``output_text``;
2. takes ``compressed_text`` (the marker-headed CCR body) from the
   response and prints ONE HookJSONOutput envelope — the harness appends
   it to the context as ``additionalContext`` (the B0 spike verdict:
   hook output is append-only; native output substitution is a later B1
   design item) — BUT only through the B1.5 no-gain guard: the envelope
   is printed only when ``compressed_text`` is MEANINGFULLY shorter than
   the raw output (an independent client-side ratio check —
   defense-in-depth against a loosened server threshold) and the raw
   output clears the minimum-size floor. A suppressed envelope is
   counted locally in the channel window's reasons map under
   ``no_gain`` (the slug the B1.5 enum addition admits on the signal
   body) — an envelope-less attempt still counts in n (it happened),
   but it is not silent.
3. keeps the B1.3 n-side bookkeeping (ADR-0053 §Контролы B п.3): a
   per-session counter of its own channel attempts (n) and transport
   failures (POST failed / timed out / non-2xx — the client-side
   ``transport_error``), persisted in a tmpfs ledger next to the
   turn-usage sender's; when the window is big enough (≥20 calls or
   ≥600 s old) it POSTs ONE ``POST /signals/tool-calls`` counter chunk
   — the m-side ledger cannot see the calls that never arrived, so the
   channel-completeness reconciliation (the B1.3 manager job) needs the
   client to report its OWN counts.

Fail-open contract (ADR-0053 §B controls): a DEADLINE of 10 s
(overridable). On timeout, refused call, or any error the script prints
NOTHING and exits 0 — an empty successful hook answer, so the agent turn
never stalls or fails on telemetry. Skips are loud server-side (the
core logs the typed skip events and the channel reconciliation (n↔m)
counts the drift — the B1 gate), and the ONE client-side skip — the B1.5
no-gain guard suppressing a near-verbatim envelope — is counted locally
in the window's reasons map (``no_gain``), never silent. The counter
chunk is
sent at the END of the hook, bounded by the SAME deadline budget, and a
failed signal send never loses the counters — the window simply stays
pending and the next trigger re-sends it (at-least-once, dedup-free by
design; the drift threshold tolerates the rare replay).

Secrets discipline: the agent token (if present) is read from the
canonical file (ADR-0052 pattern, 0600) and only ever placed into the
``Authorization`` header — never logged, never echoed, never stored.

stdlib only — run as ``python3 -I vesma-posttooluse-ccr.py``.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib import error as _urlerror
from urllib import request as _urlrequest

#: Core REST base (ApiConfig defaults: loopback bind, port 8787).
DEFAULT_API_URL = "http://127.0.0.1:8787"

#: Canonical agent-token file (ADR-0052 pattern; 0600, host-local).
DEFAULT_TOKEN_FILE = "~/.secrets/vesma_zcode_agent_token"

#: Harness identity slug threaded onto the CCR cache row (A2 N2 mandate).
AGENT_ID = "zcode"

#: Whole-hook deadline (seconds). The zcode hook runner kills hooks on
#: ITS timeout too — this deadline is the inner guarantee: return an
#: empty SUCCESS before the runner ever sees a timeout.
DEFAULT_DEADLINE_S = 10.0

#: Floor for the derived HTTP timeout — too small to be useful → skip.
MIN_HTTP_TIMEOUT_S = 0.5

#: B1.5 no-gain guard (defect 1611406c), client-side defense-in-depth:
#: the envelope goes out ONLY for a genuinely shorter compressed body.
#: Two legs, both env-overridable (the existing knob style); the
#: ``_env_int`` / ``_env_float`` helpers reject non-positive values, so
#: the guard cannot be disabled from the environment — it is a floor,
#: not a preference:
#:   * ``VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS`` — outputs smaller than
#:     this never get an envelope (default aligned with the server's
#:     ``hooks.min_output_chars`` default of 2,048);
#:   * ``VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO`` — the compressed body
#:     must be at most this FRACTION of the raw output's length
#:     (default 0.8, i.e. ≥20% shorter), independent of whatever the
#:     server's own threshold decided.
MIN_OUTPUT_CHARS = 2_048
MAX_COMPRESSED_RATIO = 0.8

#: B1.3 signal cadence: send the counter chunk after this many channel
#: attempts in the window, or when the window is this many seconds old.
#: Overridable (VESMA_CODEMODE_SIGNAL_EVERY_CALLS / _EVERY_SEC); both
#: floors keep the signal orders of magnitude below the server's 429
#: rate cap (120 signals/min per harness).
SIGNAL_EVERY_CALLS = 20
SIGNAL_EVERY_SEC = 600.0

#: Tmpfs ledger cap — the per-session state is a few integers; the cap
#: exists only to bound a pathological reasons map.
LEDGER_MAX_REASON_KEYS = 32


def _deadline() -> float:
    raw = os.environ.get("VESMA_POSTTOOLUSE_TIMEOUT_S", "").strip()
    try:
        value = float(raw)
        return value if value > 0 else DEFAULT_DEADLINE_S
    except ValueError:
        return DEFAULT_DEADLINE_S


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def pick(payload: dict[str, Any], *names: str) -> Any:
    """First present non-None value among ``names`` (payloads duplicate keys)."""
    for name in names:
        value = payload.get(name)
        if value is not None:
            return value
    return None


def read_hook_payload(stream: Any | None = None) -> dict[str, Any]:
    """Parse the hook payload from stdin; any failure yields ``{}``.

    ``stream`` defaults to ``sys.stdin`` RESOLVED AT CALL TIME (a default
    of ``sys.stdin`` would bind the real stdin at import). Bytes- and
    text-returning streams are both accepted.
    """
    try:
        if stream is None:
            stream = sys.stdin
        raw = stream.buffer.read() if hasattr(stream, "buffer") else stream.read()
        obj = (
            json.loads(raw)
            if isinstance(raw, str)
            else json.loads(raw.decode("utf-8", errors="replace"))
        )
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def normalize_output(payload: dict[str, Any]) -> str | None:
    """The raw tool output as text; ``None`` → nothing worth compressing.

    Live payloads carry ``tool_response`` (snake_case) and ``toolResponse``
    (camelCase). Strings pass as-is; structured values are serialized
    deterministically so the CCR content hash is stable per call.
    """
    raw = pick(payload, "tool_response", "toolResponse", "tool_output", "output")
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw or None
    if isinstance(raw, (dict, list)):
        try:
            return json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return None
    return str(raw)


def resolve_session(payload: dict[str, Any]) -> str | None:
    """Session id from the payload, falling back to ``ZCODE_SESSION_ID``."""
    session = pick(payload, "session_id", "sessionId")
    if isinstance(session, str) and session.strip():
        return session.strip()[:128]
    env_session = os.environ.get("ZCODE_SESSION_ID", "").strip()
    return env_session[:128] or None


def resolve_project(payload: dict[str, Any]) -> str:
    """Project slug — the workspace basename; the REST identity spine
    mandates a non-empty project (min_length=1), hence the fallback."""
    cwd = pick(payload, "cwd")
    if isinstance(cwd, str) and cwd.strip():
        base = os.path.basename(cwd.rstrip("/"))
        if base:
            return base[:128]
    return "unknown"


def read_token() -> str | None:
    """The canonical agent token, never logged, never echoed (ADR-0052)."""
    path = Path(os.environ.get("VESMA_AGENT_TOKEN_FILE") or DEFAULT_TOKEN_FILE).expanduser()
    try:
        token = path.read_text(encoding="utf-8").strip()
        return token or None
    except OSError:
        return None


def post_hook(url: str, body: dict[str, Any], token: str | None, timeout: float) -> dict[str, Any]:
    """One POST /hooks/post_tool_call; returns the parsed JSON or raises."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = _urlrequest.Request(
        url + "/hooks/post_tool_call",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with _urlrequest.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    obj = json.loads(raw)
    return obj if isinstance(obj, dict) else {}


def build_context_envelope(compressed_text: str) -> dict[str, Any]:
    """The HookJSONOutput envelope: append-only ``additionalContext``."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": compressed_text,
        }
    }


def is_no_gain(output_text: str, compressed_text: str) -> bool:
    """The B1.5 client-side no-gain guard (defense-in-depth).

    True → the envelope must NOT be emitted: the raw output is below the
    size floor, or the compressed body is not meaningfully shorter than
    the raw output (the length ratio check is computed HERE, from the
    bytes this wrapper itself sent — never from a server-declared
    field). A duplicate in the ``additionalContext`` lane is
    token-negative: the window pays for the raw output AND the copy.
    """
    min_chars = _env_int("VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS", MIN_OUTPUT_CHARS)
    if len(output_text) < min_chars:
        return True
    max_ratio = _env_float("VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO", MAX_COMPRESSED_RATIO)
    return len(compressed_text) > max_ratio * len(output_text)


# ── B1.3: the n-side channel bookkeeping ──────────────────────────────────────


def classify_transport_error(exc: Exception) -> str:
    """One client transport-failure class slug (the closed signal domain).

    ``timeout`` — the HTTP budget or the socket read fired; ``http_4xx`` /
    ``http_5xx`` — the core answered but refused/errored; ``connection_error``
    — the request never reached the core (DNS/refused/reset); everything
    else is the catch-all ``transport_error`` (the slug B1.2 reserved for
    exactly this reconciliation semantics).
    """
    if isinstance(exc, _urlerror.HTTPError):
        return "http_5xx" if exc.code >= 500 else "http_4xx"
    reason = getattr(exc, "reason", None)
    if isinstance(exc, (socket.timeout, TimeoutError)) or isinstance(
        reason, (socket.timeout, TimeoutError)
    ):
        return "timeout"
    if isinstance(exc, _urlerror.URLError) or isinstance(reason, OSError):
        return "connection_error"
    return "transport_error"


def channel_ledger_path(session: str) -> Path:
    """Per-session channel ledger — a NEIGHBOR file of the turn-usage
    sender's tmpfs ledger (same directory default, env-overridable)."""
    base = os.environ.get("VESMA_CODEMODE_CHANNEL_LEDGER_DIR") or os.path.join(
        os.environ.get("XDG_RUNTIME_DIR") or "/dev/shm", "vesma-turn-usage"
    )
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in session)[:128]
    return Path(base) / f"channel-{safe}.json"


def _fresh_window(now: float) -> dict[str, Any]:
    return {"since_ts": now, "n": 0, "transport_errors": 0, "reasons": {}}


def load_channel_ledger(path: Path) -> dict[str, Any]:
    """Read (and normalize) the session's counter ledger; junk → fresh."""
    ledger = {"v": 1, "signal_seq": 0, "window": _fresh_window(time.time())}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ledger
    if not isinstance(obj, dict):
        return ledger
    seq = obj.get("signal_seq")
    ledger["signal_seq"] = (
        seq if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0 else 0
    )
    window = obj.get("window")
    if isinstance(window, dict):
        since = window.get("since_ts")
        n = window.get("n")
        te = window.get("transport_errors")
        reasons = window.get("reasons")
        if isinstance(since, (int, float)) and not isinstance(since, bool) and since > 0:
            ledger["window"]["since_ts"] = float(since)
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            ledger["window"]["n"] = n
        if isinstance(te, int) and not isinstance(te, bool) and te > 0:
            ledger["window"]["transport_errors"] = te
        if isinstance(reasons, dict):
            clean = {
                k: v
                for k, v in list(reasons.items())[:LEDGER_MAX_REASON_KEYS]
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0
            }
            ledger["window"]["reasons"] = clean
    return ledger


def save_channel_ledger(path: Path, ledger: dict[str, Any]) -> None:
    """Persist the ledger atomically (crash → either old or new, not partial).

    Loss is survivable — the counters degrade to a smaller n and the
    drift verdict stays honest about the channel (a lost window LOOKS
    like transport losses, which is what it operationally was).
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(ledger, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".channel-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except OSError:
        pass


def record_attempt(
    ledger: dict[str, Any],
    reason_slug: str | None,
    *,
    skip_slug: str | None = None,
) -> None:
    """One channel attempt: n always; on failure the class + the counter.

    ``skip_slug`` (B1.5) is a LOCAL skip attribution — an envelope
    suppressed by the client-side no-gain guard counts under
    ``no_gain`` in the window's reasons map WITHOUT touching
    ``transport_errors`` (the attempt DID reach the core and was
    answered; nothing transport-shaped failed).
    """
    ledger["window"]["n"] = int(ledger["window"]["n"]) + 1
    if reason_slug is not None:
        ledger["window"]["transport_errors"] = int(ledger["window"]["transport_errors"]) + 1
        reasons = ledger["window"]["reasons"]
        reasons[reason_slug] = int(reasons.get(reason_slug, 0)) + 1
    if skip_slug is not None:
        reasons = ledger["window"]["reasons"]
        reasons[skip_slug] = int(reasons.get(skip_slug, 0)) + 1


def should_send_signal(ledger: dict[str, Any], now: float) -> bool:
    """The window is big (calls) or old (seconds) enough to report."""
    window = ledger["window"]
    every_calls = _env_int("VESMA_CODEMODE_SIGNAL_EVERY_CALLS", SIGNAL_EVERY_CALLS)
    every_sec = _env_float("VESMA_CODEMODE_SIGNAL_EVERY_SEC", SIGNAL_EVERY_SEC)
    if int(window["n"]) >= every_calls:
        return True
    since = float(window["since_ts"])
    return since > 0 and (now - since) >= every_sec


def build_signal_body(ledger: dict[str, Any], session: str) -> dict[str, Any]:
    """The POST /signals/tool-calls body for the current window."""
    window = ledger["window"]
    return {
        "harness_id": AGENT_ID,
        "session": session,
        "seq": int(ledger["signal_seq"]) + 1,
        "since_ts": float(window["since_ts"]),
        "n": int(window["n"]),
        "transport_errors": int(window["transport_errors"]),
        "reason_counts": dict(window["reasons"]),
    }


def post_signal(
    url: str, body: dict[str, Any], token: str | None, timeout: float
) -> tuple[int, str]:
    """One POST /signals/tool-calls; returns (status, body) or raises."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = _urlrequest.Request(
        url + "/signals/tool-calls",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with _urlrequest.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def apply_signal_sent(ledger: dict[str, Any], now: float) -> None:
    """Advance the signal seq and open a fresh window (only after a 202)."""
    ledger["signal_seq"] = int(ledger["signal_seq"]) + 1
    ledger["window"] = _fresh_window(now)


def log_channel_failure(message: str) -> None:
    """One content-free failure line; the log is optional, capped, never loud."""
    path = os.environ.get("VESMA_CODEMODE_CHANNEL_LOG")
    if not path:
        return
    try:
        log_path = Path(path).expanduser()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}\n"
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
        lines = log_path.read_text(encoding="utf-8").splitlines()
        if len(lines) > 200:
            log_path.write_text("\n".join(lines[-200:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def run_channel_bookkeeping(
    session: str,
    reason_slug: str | None,
    remaining: float,
    started: float,
    *,
    skip_slug: str | None = None,
) -> None:
    """Persist the attempt and, when the window triggers, send the signal.

    Called at the END of the hook (after the envelope decision is out).
    ``skip_slug`` carries the B1.5 local no-gain attribution (see
    :func:`record_attempt`). The signal POST is bounded by the SAME
    deadline budget — it never outlives the hook's contract; anything
    it fails at is swallowed (fail-open).
    """
    try:
        ledger_path = channel_ledger_path(session)
        ledger = load_channel_ledger(ledger_path)
        record_attempt(ledger, reason_slug, skip_slug=skip_slug)
        save_channel_ledger(ledger_path, ledger)
        if not should_send_signal(ledger, time.time()):
            return
        if remaining < MIN_HTTP_TIMEOUT_S:
            return  # no budget left — the window stays pending, no error
        body = build_signal_body(ledger, session)
        budget = remaining - (time.monotonic() - started)
        if budget < MIN_HTTP_TIMEOUT_S:
            return  # the main call ate the deadline — window stays pending
        api_url = os.environ.get("VESMA_API_URL") or DEFAULT_API_URL
        try:
            status, _raw = post_signal(api_url, body, read_token(), min(budget, 2.0))
        except Exception as exc:
            log_channel_failure(f"channel signal failed: {type(exc).__name__}")
            return  # window kept — the next trigger retries
        if status != 202:
            log_channel_failure(f"channel signal unexpected status: {status}")
            return
        apply_signal_sent(ledger, time.time())
        save_channel_ledger(ledger_path, ledger)
    except Exception as exc:  # bookkeeping must never surface (fail-open)
        log_channel_failure(f"channel bookkeeping error: {type(exc).__name__}")


def main() -> int:
    """The hook entry point — ALWAYS exits 0; silence on any failure."""
    deadline = _deadline()
    started = time.monotonic()
    try:
        payload = read_hook_payload()
        session = resolve_session(payload)
        output_text = normalize_output(payload)
        if not session or not output_text:
            return 0  # nothing identifiable or nothing to compress
        remaining = deadline - (time.monotonic() - started)
        if remaining < MIN_HTTP_TIMEOUT_S:
            return 0  # budget already blown — never stall the turn
        tool_name = pick(payload, "tool_name", "toolName")
        body: dict[str, Any] = {
            "session": session,
            "project": resolve_project(payload),
            "agent": AGENT_ID,
            "tool_name": str(tool_name)[:128] if isinstance(tool_name, str) else "unknown",
            "output_text": output_text,
            "auto_compress": True,
        }
        token = read_token()
        reason_slug: str | None = None
        obj: dict[str, Any] = {}
        try:
            obj = post_hook(
                os.environ.get("VESMA_API_URL") or DEFAULT_API_URL,
                body,
                token,
                remaining,
            )
        except Exception as exc:
            # The attempt entered the channel but never landed — exactly
            # the client-side transport_error the n-side must count.
            reason_slug = classify_transport_error(exc)
        compressed = obj.get("compressed_text")
        skip_slug: str | None = None
        if isinstance(compressed, str) and compressed:
            # B1.5 no-gain guard: the envelope goes out only when the
            # compressed body genuinely earns its window lane (the
            # client's own ratio + floor check, independent of the
            # server's threshold). A suppressed envelope is counted
            # locally under ``no_gain`` — the attempt still counts in n,
            # the skip is not silent.
            if is_no_gain(output_text, compressed):
                skip_slug = "no_gain"
            else:
                sys.stdout.write(json.dumps(build_context_envelope(compressed)) + "\n")
                sys.stdout.flush()
        # B1.3 bookkeeping LAST: the envelope decision is already out,
        # the signal is bounded by the remaining budget, every failure
        # is swallowed.
        run_channel_bookkeeping(session, reason_slug, remaining, started, skip_slug=skip_slug)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
