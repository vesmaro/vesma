"""Log masking — the ONE choke every log sink passes through (ADR-0054).

Every sink masks through :func:`mask_log_text` — the logging chain
(:class:`MaskingFormatter` on the console and file handlers), the
supervisor child forward (``emit_child_forward``), the logsink emitters
and the history journal (they write outside the logging chain). Two
tiers, per the committee verdict:

1. **Structured fast-path** — ``key=value`` fields whose KEY is
   credential-shaped (``KEY_BLOCKLIST``) are replaced by key alone,
   before any regex runs (~zero cost tier).
2. **Detector pass** — :func:`vesma.secrets_detector.detect_secrets` +
   :func:`redact_content` on the free text. The canonical id shapes
   (uuid4, hex trace-ids) sit below the detector's entropy threshold by
   construction and are never painted; random base64 blobs are — that
   is the detector working as designed. FP tuning happens INSIDE
   ``secrets_detector`` — never a second scanner.

Failure semantics (dual fail, node 3):

- **Import failure** of ``secrets_detector`` propagates at import time —
  a sink that requires masking refuses to start (fail-on-start).
- **Runtime failure** on a specific record never emits the raw record:
  the placeholder goes out instead, and the error counter is bumped.
  This module NEVER logs through the logging chain — masking runs
  inside ``Formatter.format``, and a logging call here would recurse
  into itself.

Secrets discipline: this file and its tests never contain real
credentials; fixtures use obviously fake values only.
"""

from __future__ import annotations

import logging
import re
from typing import Final

from vesma.secrets_detector import detect_secrets, redact_content

__all__ = [
    "KEY_BLOCKLIST",
    "MASK_ERROR_PLACEHOLDER",
    "MaskingFormatter",
    "mask_error_count",
    "mask_log_text",
]

#: Emitted instead of a record whose masking failed — a raw record is
#: NEVER written (ADR-0054 node 3, runtime leg of the dual fail).
MASK_ERROR_PLACEHOLDER: Final[str] = "<log-record-mask-error>"

#: Structured-field keys whose values are masked by KEY alone (fast tier).
#: Matched case-insensitively against the exact key token.
KEY_BLOCKLIST: Final[frozenset[str]] = frozenset(
    {
        "token",
        "key",
        "secret",
        "password",
        "passwd",
        "passphrase",
        "pwd",
        "auth",
        "authorization",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "session_token",
        "client_secret",
        "bearer",
        "credential",
        "credentials",
        "private_key",
    }
)

# ``key=value`` with a single-space-free value — the §3.4 k=v shape and
# the general ``key=value`` logging convention. The key is a short token;
# the value runs to the next whitespace.
_KV_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w.-])(?P<key>[A-Za-z_][A-Za-z0-9_.-]{0,63})=(?P<value>\S+)"
)

#: Module-level runtime-failure counter (the born-final counter leg). The
#: service layer may surface it; masking itself must never log.
_mask_errors: int = 0


def mask_error_count() -> int:
    """Runtime masking failures since process start (test/ops accessor)."""
    return _mask_errors


def _mask_structured(text: str) -> str:
    """Replace values of credential-shaped ``key=value`` fields."""

    def _sub(match: re.Match[str]) -> str:
        key = match.group("key").lower()
        if key in KEY_BLOCKLIST:
            return f"{match.group('key')}=<REDACTED:key>"
        return match.group(0)

    return _KV_RE.sub(_sub, text)


def mask_log_text(text: str) -> str:
    """Mask one log line — the single entry point of every sink.

    Two tiers: structured ``key=value`` fields with credential-shaped
    keys are masked by key first; the detector pass then covers the free
    text. A detector failure on this line yields the placeholder and
    bumps the error counter — the raw line never leaves the process.
    """
    if not text:
        return text
    global _mask_errors
    try:
        masked = _mask_structured(text)
        findings = detect_secrets(masked)
        if not findings:
            return masked
        return redact_content(masked, findings)
    except Exception:
        # Fail-closed for content: never emit the raw record. No logging
        # call here — masking runs inside Formatter.format and a logging
        # call would recurse.
        _mask_errors += 1
        return MASK_ERROR_PLACEHOLDER


class MaskingFormatter(logging.Formatter):
    """Formatter that passes the rendered line through ``mask_log_text``.

    Console masked = file masked (the terminal is copy-pasted into
    issues — the classic leak channel). Level-independent by design:
    DEBUG records pass the same choke (the DEBUG-token pin).
    """

    def format(self, record: logging.LogRecord) -> str:
        return mask_log_text(super().format(record))
