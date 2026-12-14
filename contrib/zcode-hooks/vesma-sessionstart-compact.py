#!/usr/bin/env python3
"""zcode SessionStart hook → compaction probe ledger (card 657b3bd0, N4).

The compaction bridge's PoC probe (step 1 of the «ждут владельца» plan):
the zcode hook surface has NO compaction event, but the harness DOES run
SessionStart hooks with source="compact" AFTER a compaction. This probe
records — per firing, ONE JSONL line in a tmpfs ledger — exactly what
the harness hands the hook and whether the pre-compaction transcript
stays reachable on disk:

* the payload's KEY NAMES (never values, except ids/source/cwd);
* the transcript probe: path present? file exists? size? mtime?

The bridge body (POST /context/rewrite with the recovered window) is
ACTIVATED BY EVIDENCE: after one real compaction the ledger answers
whether step 2a (the in-repo bridge posting the recovered window) is
possible, or step 2b (a harness-side PreCompact hook — cross-project,
the owner's call) is required. NO content is sent anywhere by this
script.

Wiring is OPERATOR OPT-IN (the manual-fragment precedent; card 320a5e69
tracks moving the family into the plugin's hooks.json): add to the
user-config hooks.events a SessionStart entry whose matcher is
"compact" (the script re-checks ``source`` itself, so a bare matcher
also works) running this script with ``python3 -I``.

Fail-open: any error exits 0 with no output — a session start (compact
or not) is never blocked. stdlib only.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

LEDGER_DIR_ENV = "VESMA_COMPACTION_PROBE_LEDGER_DIR"
_LEDGER_FALLBACK = os.path.join(
    os.environ.get("XDG_RUNTIME_DIR") or "/dev/shm", "vesma-compaction"
)
LEDGER_NAME = "probe.jsonl"


def ledger_path() -> Path:
    base = os.environ.get(LEDGER_DIR_ENV) or _LEDGER_FALLBACK
    return Path(base) / LEDGER_NAME


def probe_transcript(payload: dict[str, object]) -> dict[str, object]:
    """Existence/size/mtime of the payload's transcript file — metadata
    only, the bytes are never read into the ledger."""
    for key in ("transcript_path", "transcriptPath"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            row: dict[str, object] = {"key": key, "path_present": True}
            path = Path(value)
            try:
                row["exists"] = path.is_file()
                if row["exists"]:
                    stat = path.stat()
                    row["bytes"] = stat.st_size
                    row["mtime"] = stat.st_mtime
            except OSError as exc:
                row["error"] = type(exc).__name__
            return row
    return {"path_present": False}


def probe_line(payload: dict[str, object]) -> dict[str, object]:
    """The ONE ledger row: what the harness handed the hook (key names,
    safe ids, the transcript probe). Payload VALUES are never logged —
    the secrets discipline."""
    keys = sorted(str(k) for k in payload)
    row: dict[str, object] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "event": "sessionstart-compact",
        "source": payload.get("source"),
        "session_id": payload.get("session_id") or payload.get("sessionId"),
        "cwd": payload.get("cwd"),
        "payload_keys": keys,
        "transcript": probe_transcript(payload),
    }
    return row


def main() -> int:
    try:
        raw = sys.stdin.read()
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        source = payload.get("source")
        if source != "compact":
            return 0  # a plain session start / resume — not our event
        row = probe_line(payload)
        path = ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        return 0  # fail-open: never block a session start
    return 0


if __name__ == "__main__":
    sys.exit(main())
