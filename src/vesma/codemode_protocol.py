"""CodeMode wave 1 — the sandbox IPC protocol (spec 2026-12-01 §4.1, layer 4).

The ratified phase-1 transport is **stdio**: one parent↔child pipe pair,
length-prefixed JSON frames, NO network surface. This module is the
SINGLE definition of the wire contract — pure encode/parse logic, no
I/O, no process handling — so the sandbox (child side, TypeScript) and
the bridge (host side, Python) and the tests all speak one byte-exact
language.

Ratified invariants owned here (cascade review §A.2 layer 4, §E-8):

* **length-prefix framing** — ``8 lowercase hex chars + LF + payload``.
  A frame payload is binary-safe (it carries a UTF-8 JSON document);
  payloads CONTAINING frame-like text are data, never re-interpreted
  (the §C-10 injection-in-data test parses on the length, not on
  delimiters);
* **frame size cap** — a prefix announcing more than
  :data:`FRAME_CAP_BYTES` is refused BEFORE any payload read
  (fail-closed, the §C-8 oversized-frame gate);
* **strict parsing** — any stdout byte outside a well-formed frame is a
  :class:`ProtocolError`. Sandbox code MAY garbage its stdout (§E-8:
  the host must parse strictly); the prelude keeps ``console.*`` off
  stdout so honest code stays clean, hostile bytes are detected;
* **EOF is fail-closed** — a stream ending mid-frame or before the
  handshake raises :class:`ProtocolEofError` (never silence, §4.1);
* **hello handshake** — the FIRST child→host frame MUST be a
  ``hello`` carrying the stubs version; a mismatch is a protocol
  error (the version pin pair, spec §4.1 transport paragraph).

Direction convention (one pipe pair): child→host frames ride the
child's stdout, host→child frames ride the child's stdin. Message
types are the CLOSED :data:`MESSAGE_TYPES` set.
"""

from __future__ import annotations

import json
from typing import Any, Final

#: The length prefix: 8 lowercase hex digits then a single LF. 8 hex
#: digits cap the addressable length at 4 GiB — far above the frame
#: cap, so the cap (not the encoding) is always the binding limit.
_PREFIX_LEN: Final[int] = 9  # 8 hex + "\n"

#: Maximum frame payload size in bytes (the ratified frame cap, layer 4
#: §A.2). Requests (verb+args) and responses (JSON results) both fit
#: well under 1 MiB; the cap is deliberately generous because the
#: per-call output cap (``hooks.max_output_chars``) is the REAL output
#: budget enforced by the bridge — this cap only bounds the transport.
FRAME_CAP_BYTES: Final[int] = 4 * 1024 * 1024

#: Closed message-type set (born-final; extending requires a protocol
#: version bump — the handshake pins the whole contract).
MESSAGE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "hello",  # child → host, first frame, carries stubs_version
        "hello_ok",  # host → child, handshake acceptance
        "call",  # child → host, one tool invocation
        "call_result",  # host → child, answer to a "call" by id
        "result",  # child → host, the run's final output
        "aborted",  # host → child, run refused (reason enum inside)
    }
)

#: Handshake protocol version of THIS build (bump on any wire change).
PROTOCOL_VERSION: Final[int] = 1


class ProtocolError(Exception):
    """A strict-parse violation — the fail-closed transport verdict.

    Carries a SHORT machine slug only (no raw bytes, no payloads — the
    slug lands in ``codemode_events`` meta and error envelopes, both
    C5-adjacent surfaces)."""


class ProtocolEofError(ProtocolError):
    """The stream ended before a complete frame arrived (§4.1: EOF =
    fail-closed — a broken channel is a refusal, not silence)."""


def encode_frame(payload: bytes) -> bytes:
    """Encode one frame: ``8-hex-length + LF + payload``.

    Raises ``ValueError`` when the payload exceeds
    :data:`FRAME_CAP_BYTES` — the encoder refuses what the parser
    would refuse (one cap, both directions).
    """
    if len(payload) > FRAME_CAP_BYTES:
        raise ValueError(f"frame payload {len(payload)} exceeds cap {FRAME_CAP_BYTES}")
    return b"%08x\n" % len(payload) + payload


def encode_json_frame(obj: Any) -> bytes:
    """Encode a Python object as one JSON frame (compact, UTF-8)."""
    return encode_frame(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


class FrameParser:
    """Strict incremental frame parser over a byte stream.

    Feed raw bytes via :meth:`feed`; complete frames come back as a
    list of ``(payload_bytes,)`` … as raw ``bytes`` — the JSON decode
    happens in :meth:`parse_message` so the size check lands BEFORE
    any JSON work (a hostile megabyte announcement never reaches
    ``json.loads``; the cap is checked on the PREFIX, not after
    buffering).

    Strictness contract (§E-8): every byte fed must belong to exactly
    one frame — a byte outside a frame (before a prefix, or payload
    bytes left over at EOF) raises :class:`ProtocolError`. There is NO
    resync, NO skipping, NO delimiter sniffing.
    """

    __slots__ = ("_buf", "_need", "_state")

    def __init__(self) -> None:
        self._buf = bytearray()
        self._state = "prefix"  # "prefix" | "payload"
        self._need = 0

    def feed(self, data: bytes) -> list[bytes]:
        """Consume bytes, return complete frame payloads in order."""
        self._buf.extend(data)
        frames: list[bytes] = []
        while True:
            if self._state == "prefix":
                if len(self._buf) < _PREFIX_LEN:
                    break
                head = bytes(self._buf[:_PREFIX_LEN])
                if head[8:9] != b"\n":
                    raise ProtocolError("frame_prefix_malformed")
                try:
                    length = int(head[:8], 16)
                except ValueError as exc:
                    raise ProtocolError("frame_prefix_nan") from exc
                if length > FRAME_CAP_BYTES:
                    raise ProtocolError("frame_too_large")
                del self._buf[:_PREFIX_LEN]
                self._need = length
                self._state = "payload"
            else:  # payload
                if len(self._buf) < self._need:
                    break
                frames.append(bytes(self._buf[: self._need]))
                del self._buf[: self._need]
                self._state = "prefix"
        return frames

    def feed_eof(self) -> list[bytes]:
        """Flush at EOF — fail-closed: leftovers are a protocol error.

        A clean EOF is only legal between frames (state back on
        ``prefix`` with an empty buffer). Anything else — a truncated
        prefix, a truncated payload, stray bytes — raises. The caller
        (bridge) treats a clean-between-frames EOF as "child stopped
        speaking" and still fails the run (§4.1 EOF = fail-closed);
        the parser itself only rejects MALFORMED tails here.
        """
        if self._state == "payload" and self._need:
            raise ProtocolEofError("frame_truncated_at_eof")
        if self._buf:
            raise ProtocolError("stray_bytes_at_eof")
        return []


def parse_message(payload: bytes) -> dict[str, Any]:
    """Decode one frame payload into a protocol message (strict).

    A message MUST be a JSON object with a ``type`` inside the closed
    :data:`MESSAGE_TYPES` set. Everything else is a protocol error —
    the closed set is the layer-4 allowlist mirror (default-DENY holds
    on the wire too, not only on verbs).
    """
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("frame_not_json") from exc
    if not isinstance(obj, dict):
        raise ProtocolError("frame_not_object")
    mtype = obj.get("type")
    if mtype not in MESSAGE_TYPES:
        raise ProtocolError("unknown_message_type")
    return obj


def hello_message(stubs_version: str) -> dict[str, Any]:
    """The child's first frame (build-side constructor)."""
    return {"type": "hello", "protocol": PROTOCOL_VERSION, "stubs_version": stubs_version}


def validate_hello(msg: dict[str, Any], *, expected_stubs_version: str) -> None:
    """Host-side handshake check — raise ``ProtocolError`` on mismatch.

    Both halves are pinned: the protocol version AND the stubs version
    (the stubs↔bridge version pair of §4.1). One-sided builds can never
    talk to each other — that is the point.
    """
    if msg.get("protocol") != PROTOCOL_VERSION:
        raise ProtocolError("handshake_protocol_mismatch")
    if msg.get("stubs_version") != expected_stubs_version:
        raise ProtocolError("handshake_stubs_mismatch")


__all__ = [
    "FRAME_CAP_BYTES",
    "MESSAGE_TYPES",
    "PROTOCOL_VERSION",
    "FrameParser",
    "ProtocolEofError",
    "ProtocolError",
    "encode_frame",
    "encode_json_frame",
    "hello_message",
    "parse_message",
    "validate_hello",
]
