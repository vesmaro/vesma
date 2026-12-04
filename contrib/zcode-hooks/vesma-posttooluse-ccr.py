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
   design item).

Fail-open contract (ADR-0053 §B controls): a DEADLINE of 10 s
(overridable). On timeout, refused call, or any error the script prints
NOTHING and exits 0 — an empty successful hook answer, so the agent turn
never stalls or fails on telemetry. Skips are loud server-side, not
client-side: the core logs the typed skip events and the channel
reconciliation (n↔m) counts the drift (B1 gate).

Secrets discipline: the agent token (if present) is read from the
canonical file (ADR-0052 pattern, 0600) and only ever placed into the
``Authorization`` header — never logged, never echoed, never stored.

stdlib only — run as ``python3 -I vesma-posttooluse-ccr.py``.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any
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


def _deadline() -> float:
    raw = os.environ.get("VESMA_POSTTOOLUSE_TIMEOUT_S", "").strip()
    try:
        value = float(raw)
        return value if value > 0 else DEFAULT_DEADLINE_S
    except ValueError:
        return DEFAULT_DEADLINE_S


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
        obj = post_hook(
            os.environ.get("VESMA_API_URL") or DEFAULT_API_URL,
            body,
            token,
            remaining,
        )
        compressed = obj.get("compressed_text")
        if isinstance(compressed, str) and compressed:
            sys.stdout.write(json.dumps(build_context_envelope(compressed)) + "\n")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
