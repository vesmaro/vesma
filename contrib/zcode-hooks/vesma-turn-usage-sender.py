#!/usr/bin/env python3
"""zcode Stop-hook sender: harness turn-usage signals → vesma (ADR-0053 B1.1).

Wired as a zcode user-config ``Stop`` hook (see
``docs/en/admin/runbooks/zcode-codemode-wiring.md``). On every Stop event
the hook runner pipes a JSON payload on stdin (``session_id``/``cwd``/
``traceId`` keys observed in live payloads; ``ZCODE_SESSION_ID`` env as a
fallback). The sender then:

1. reads the session's model-I/O rollout
   (``~/.zcode/cli/rollout/model-io-<session>.jsonl``);
2. extracts per-request usage (``response.usage``: inputTokens /
   cacheReadTokens / cacheWriteTokens / outputTokens) and groups the
   requests into harness turns by ``turnId``;
3. POSTs ONE ``POST /signals/turn-usage`` batch per server-contract chunk
   (the contract is ``TurnUsageSignalIn`` in ``src/vesma/api/main.py`` —
   1..500 turns, epoch-SECOND timestamps, ``harness_id='zcode'``);
4. keeps a per-session ledger of already-sent turn ids so a replayed Stop
   never re-POSTs a turn: the money plane dedups on
   ``(harness_id, session, turn_id)``, but the shadow coverage write
   (``record_codemode_coverage``) is a plain INSERT — replayed signals
   would duplicate coverage rows, so dedup is enforced CLIENT-side here.

Fail-open contract (ADR-0053 §B controls): ANY failure — missing payload,
unreadable rollout, dead core, timeout — is swallowed and the script
exits 0. The agent turn is never blocked or failed by telemetry. Failures
append one content-free line to the log file (no payload, no token).

Secrets discipline: the agent token (if present) is read from the
canonical file (ADR-0052 pattern, 0600) and only ever placed into the
``Authorization`` header. It is never logged, never written to disk by
this script, and never appears in error messages.

stdlib only — run as ``python3 -I vesma-turn-usage-sender.py``.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib import request as _urlrequest

#: Harness identity slug (server rate-caps and dedups per harness_id).
HARNESS_ID = "zcode"

#: Core REST base (ApiConfig defaults: loopback bind, port 8787).
DEFAULT_API_URL = "http://127.0.0.1:8787"

#: Canonical agent-token file (ADR-0052 pattern; 0600, host-local).
DEFAULT_TOKEN_FILE = "~/.secrets/vesma_zcode_agent_token"

#: Default zcode rollout directory (model-I/O JSONL per session).
DEFAULT_ROLLOUT_DIR = "~/.zcode/cli/rollout"

#: Server contract: TurnUsageSignalIn.turns is capped at 500 per batch.
TURN_BATCH_CAP = 500

#: HTTP timeout for one POST (seconds). A Stop hook must stay quick; the
#: server answers 202 in single-digit milliseconds on a live core.
DEFAULT_HTTP_TIMEOUT_S = 5.0

#: Ledger cap — enough ids for the longest session, a few KB at most.
LEDGER_MAX_IDS = 4000


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def pick(payload: dict[str, Any], *names: str) -> Any:
    """First present non-None value among ``names`` (payloads duplicate keys).

    Live zcode hook payloads carry BOTH spellings of identity keys
    (``session_id`` and ``sessionId``, observed on 295 live PostToolUse
    events during the B0 spike), so every reader here is tolerant.
    """
    for name in names:
        value = payload.get(name)
        if value is not None:
            return value
    return None


def read_hook_payload(stream: Any | None = None) -> dict[str, Any]:
    """Parse the hook payload from stdin; any failure yields ``{}``.

    ``stream`` defaults to ``sys.stdin`` RESOLVED AT CALL TIME (a default
    of ``sys.stdin`` would bind the real stdin at import — the hook
    runner's pipe must be read fresh). Bytes- and text-returning streams
    are both accepted.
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


def resolve_session(payload: dict[str, Any]) -> str | None:
    """Session id from the payload, falling back to ``ZCODE_SESSION_ID``."""
    session = pick(payload, "session_id", "sessionId")
    if isinstance(session, str) and session.strip():
        return session.strip()[:128]
    env_session = os.environ.get("ZCODE_SESSION_ID", "").strip()
    return env_session[:128] or None


def resolve_project(payload: dict[str, Any]) -> str | None:
    """Project slug — the workspace basename, LOWERCASED (card 8671e11d).

    The zcode project-slug convention is lowercase ([a-z0-9_-]); the
    coverage classifier's verb window is keyed by the store's slugs
    (project:gcw, project:vesma) — a mixed-case workspace basename
    ("GCW", "AgentsGW") would never match the ledger rows and keep the
    coverage blind. Lowercasing is the slug normalization.
    """
    cwd = pick(payload, "cwd")
    if isinstance(cwd, str) and cwd.strip():
        base = os.path.basename(cwd.rstrip("/"))
        if base:
            return base.lower()[:128]
    return None


def rollout_path(session: str) -> Path:
    """The session's model-I/O rollout file (``model-io-<session>.jsonl``)."""
    base = Path(os.environ.get("VESMA_ZCODE_ROLLOUT_DIR") or DEFAULT_ROLLOUT_DIR).expanduser()
    return base / f"model-io-{session}.jsonl"


def iso_to_epoch(value: Any) -> float | None:
    """ISO-8601 (``2026-12-04T18:15:37.726Z``) → epoch seconds; None on junk."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _usum(usage: dict[str, Any], key: str) -> int:
    """One summed token counter; bool/negative/junk all degrade to 0."""
    value = usage.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def iter_usage_entries(path: Path) -> Iterator[dict[str, Any]]:
    """Yield rollout entries that carry a usable ``response.usage`` dict.

    Malformed JSONL lines and entries without usage (still-streaming
    requests) are skipped silently — a partial tail is a normal state.
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                response = entry.get("response")
                usage = response.get("usage") if isinstance(response, dict) else None
                if isinstance(usage, dict):
                    yield entry
    except OSError:
        return


def build_turns(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group rollout entries into contract turns (one per harness ``turnId``).

    The server contract makes ``requests`` the harness-reported number of
    model requests in the turn — so the grouping unit is the harness turn
    id, sums ride per-request counters, and ``ts`` is the LAST request's
    completion time (epoch seconds, sidecar convention).
    """
    grouped: dict[str, list[tuple[float, dict[str, Any]]]] = {}
    for entry in entries:
        if not _u(entry):
            continue  # a request with NO usage row is not a billed request
        turn_id = pick(entry, "turnId", "turn_id", "requestId", "request_id")
        if not isinstance(turn_id, str) or not turn_id.strip():
            continue
        ts = iso_to_epoch(pick(entry, "completedAt", "startedAt")) or time.time()
        grouped.setdefault(turn_id.strip()[:128], []).append((ts, entry))

    turns: list[dict[str, Any]] = []
    for turn_id, items in grouped.items():
        items.sort(key=lambda pair: pair[0])
        ts, last = items[-1]
        # The billed model: the LAST request's response model id, falling
        # back to the entry-level model block (both observed in rollouts).
        response = last.get("response")
        model = None
        if isinstance(response, dict):
            raw_model = response.get("modelId")
            if isinstance(raw_model, str) and raw_model.strip():
                model = raw_model.strip()[:128]
        if model is None:
            entry_model = last.get("model")
            if isinstance(entry_model, dict):
                raw_model = entry_model.get("modelId")
                if isinstance(raw_model, str) and raw_model.strip():
                    model = raw_model.strip()[:128]
        turns.append(
            {
                "turn_id": turn_id,
                "ts": ts,
                "model": model,
                "status": "completed",
                "input": sum(_usum(_u(p[1]), "inputTokens") for p in items),
                "cached_read": sum(_usum(_u(p[1]), "cacheReadTokens") for p in items),
                "cached_write": sum(_usum(_u(p[1]), "cacheWriteTokens") for p in items),
                "output": sum(_usum(_u(p[1]), "outputTokens") for p in items),
                "reasoning": 0,
                "requests": len(items),
            }
        )
    turns.sort(key=lambda t: float(t["ts"]))
    return turns


def _u(entry: dict[str, Any]) -> dict[str, Any]:
    """The usage dict of one rollout entry (``{}`` when absent — sums stay 0)."""
    response = entry.get("response")
    usage = response.get("usage") if isinstance(response, dict) else None
    return usage if isinstance(usage, dict) else {}


def ledger_path(session: str) -> Path:
    """Per-session ledger file (tmpfs by default — runtime state, not data)."""
    base = os.environ.get("VESMA_TURN_USAGE_LEDGER_DIR") or os.path.join(
        os.environ.get("XDG_RUNTIME_DIR") or "/dev/shm", "vesma-turn-usage"
    )
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in session)[:128]
    return Path(base) / f"{safe}.json"


def load_ledger(path: Path) -> set[str]:
    """Read the set of turn ids already POSTed for this session."""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        sent = obj.get("sent") if isinstance(obj, dict) else None
        if isinstance(sent, list):
            return {s for s in sent if isinstance(s, str)}
    except (OSError, ValueError):
        pass
    return set()


def save_ledger(path: Path, sent: set[str]) -> None:
    """Persist the ledger atomically (crash → either old or new, not partial)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        ids = sorted(sent)[-LEDGER_MAX_IDS:]
        payload = json.dumps({"v": 1, "sent": ids}, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".ledger-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except OSError:
        pass  # ledger loss is survivable: the server money-plane dedups


def post_batch(
    url: str, body: dict[str, Any], token: str | None, timeout: float
) -> tuple[int, str]:
    """One POST /signals/turn-usage; returns (status, body) or raises."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = _urlrequest.Request(
        url + "/signals/turn-usage",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with _urlrequest.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def read_token() -> str | None:
    """The canonical agent token, never logged, never echoed (ADR-0052)."""
    path = Path(os.environ.get("VESMA_AGENT_TOKEN_FILE") or DEFAULT_TOKEN_FILE).expanduser()
    try:
        token = path.read_text(encoding="utf-8").strip()
        return token or None
    except OSError:
        return None


def log_failure(message: str) -> None:
    """One content-free failure line; the log is capped, never loud."""
    path = os.environ.get("VESMA_TURN_USAGE_LOG")
    if not path:
        return
    try:
        log_path = Path(path).expanduser()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}\n"
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
        # Cap: keep the file bounded (tail semantics via full rewrite).
        lines = log_path.read_text(encoding="utf-8").splitlines()
        if len(lines) > 200:
            log_path.write_text("\n".join(lines[-200:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def main() -> int:
    """The hook entry point — ALWAYS exits 0 (fail-open, ADR-0053)."""
    try:
        payload = read_hook_payload()
        session = resolve_session(payload)
        if not session:
            return 0  # nothing identifiable → nothing to send
        path = rollout_path(session)
        if not path.is_file():
            return 0  # subagent-less session or rollout not yet flushed
        entries = list(iter_usage_entries(path))
        if not entries:
            return 0
        turns = build_turns(entries)
        ledger = ledger_path(session)
        sent = load_ledger(ledger)
        pending = [t for t in turns if t["turn_id"] not in sent]
        if not pending:
            return 0

        api_url = os.environ.get("VESMA_API_URL") or DEFAULT_API_URL
        token = read_token()
        timeout = _env_float("VESMA_TURN_USAGE_HTTP_TIMEOUT_S", DEFAULT_HTTP_TIMEOUT_S)
        project = resolve_project(payload)
        accepted_ids: set[str] = set()
        for start in range(0, len(pending), TURN_BATCH_CAP):
            chunk = pending[start : start + TURN_BATCH_CAP]
            body: dict[str, Any] = {
                "harness_id": HARNESS_ID,
                "session": session,
                "turns": chunk,
            }
            if project:
                body["project"] = project
                body["agent"] = HARNESS_ID
            try:
                status, _body = post_batch(api_url, body, token, timeout)
            except Exception as exc:
                log_failure(f"turn-usage send failed: {type(exc).__name__}")
                return 0  # nothing ledgered → the next Stop retries the chunk
            if status != 202:
                log_failure(f"turn-usage send unexpected status: {status}")
                return 0
            # Ledger PER CHUNK: a later chunk's failure must not re-POST
            # the chunks the server already committed (202).
            accepted_ids.update(t["turn_id"] for t in chunk)
            save_ledger(ledger, sent | accepted_ids)
    except Exception as exc:
        log_failure(f"turn-usage hook error: {type(exc).__name__}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
