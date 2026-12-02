"""CodeMode wave 1 — the host bridge: the ONLY enforcement point.

Everything the ratified contract puts on layer 4 lives here and
nowhere else (spec §4.1 «мост = ЕДИНСТВЕННАЯ точка принуждения»,
cascade review §A.2):

* **allowlist, default-DENY** — the closed phase-1 read-verb set
  (:data:`vesma.codemode.STUBBABLE_READ_VERBS`, one source of truth
  with the classifier); a call outside the set is an
  ``egress_attempt``-class violation that TRIPS THE KILL SWITCH
  (A-13: «попытка egress/вызова вне allowlist»);
* **caps** — wall-time (A-1 start value 30 s), per-call timeouts, a
  step budget, the output-volume cap (``hooks.max_output_chars``);
  ANY cap exceeded interrupts the run with the structured
  «executed partially» envelope (A-4: the run_id joins what DID
  happen through the ``codemode_events`` ledger);
* **secret scan, fail-closed** — every byte leaving the sandbox path
  (per-call results AND the final output) passes
  :func:`vesma.secrets_detector.detect_secrets`; any finding refuses
  issuance, records ``scan_refuse`` and trips the kill switch
  (A-3 + A-13 «любой scan_refuse»);
* **the journal** — 100 % of bridged activity lands in
  ``codemode_events`` (run / tool_call / fallback / cap_violation /
  scan_refuse / native_crash / egress_attempt / kill_switch /
  run_reaped) plus ``verb_metrics`` per call (A-5, C3 posture: no
  session/principal anywhere — run_id is the only handle);
* **the security kill switch** (A-13) — an in-memory latch recording
  every trip as a ``kill_switch`` event; while tripped the bridge
  refuses to spawn and returns the ``kill_switch`` envelope. The
  ratified reset is a MANUAL process restart («перезапуск — ручной»);
  the sidecar rows are the operator's audit trail;
* **native-crash classification** — a signal death NOT caused by the
  bridge (SIGSEGV/SIGABRT/OOM-abort class) is a security alarm
  (``native_crash``) and trips the switch (§4.3 alarms);
* **mint-protection seam** — phase 1 is read-only (no side effects
  can exist); wave-2 mutation verbs will ride the same dispatch, which
  already applies the mint-protection class server-side
  (validate_tag_contract/enforce_agent_tags), with this bridge's
  ``tool_call`` rows as the provenance journal line (M5's «журнал =
  100 %» half).

Dispatch goes DIRECTLY to the tool argument-handling layer
(``mcp_server._dispatch``) — the MCP protocol hop (its TextContent
wrapping, heartbeat injection and MCP-plane verb vitals) is bypassed;
this module records its own vitals with ``surface="codemode"`` so the
sandbox provenance stays honest and separable. Parity with the direct
MCP path is a TESTED invariant on every phase-1 verb for SUCCESS
results (byte-exact canonical JSON); tool-call FAILURES are
deliberately NOT byte-parity surfaces — the bridge answers with a
bounded exception-class slug, never the exception text (no store
paths, no internals across the boundary).

Timing limits this module documents honestly: a per-call timeout
interrupts the RUN and reaps the child, but the host-side dispatch
thread (plain Python) runs to completion and its result is discarded —
a thread cannot be killed; the cap still bounds what the SANDBOX sees.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vesma.codemode import STUBBABLE_READ_VERBS, CodeRunResult, error_run, ok_run
from vesma.codemode_protocol import (
    FrameParser,
    ProtocolError,
    encode_json_frame,
    parse_message,
    validate_hello,
)
from vesma.codemode_sandbox import (
    SandboxLaunch,
    SandboxProcess,
    SandboxUnavailableError,
    classify_exit,
    cleanup_scratch,
    kill_tree,
    start_sandbox,
)

_LOGGER = logging.getLogger(__name__)

#: Dispatch type: the tool argument-handling layer (mcp_server._dispatch).
Dispatch = Callable[[str, dict[str, Any]], Awaitable[Any]]
#: The sidecar event writer (MetricsStore.record_codemode_event twin).
EventWriter = Callable[..., Any]
#: The verb-ledger writer (MemoryManager.record_verb_vitals twin).
VerbWriter = Callable[..., Any]
#: The secret scanner (detect_secrets twin) — truthy return = a hit.
Scanner = Callable[[str], Any]


@dataclass
class RunOutcome:
    """What one run leaves behind — envelope plus the (data) output."""

    envelope: CodeRunResult
    output: Any = None


class KillSwitch:
    """The A-13 latch: trips once, resets only with a fresh process."""

    def __init__(self) -> None:
        self._tripped = False
        self._reason: str | None = None

    @property
    def tripped(self) -> bool:
        return self._tripped

    @property
    def reason(self) -> str | None:
        return self._reason

    def trip(self, reason: str) -> None:
        """Idempotent; the FIRST reason wins (the audit anchor)."""
        if not self._tripped:
            self._tripped = True
            self._reason = reason


@dataclass
class BridgeCaps:
    """The enforced cap set (A-1; config values land via the tool layer)."""

    wall_time_sec: float = 30.0
    per_call_timeout_sec: float = 10.0
    max_steps: int = 200
    max_output_chars: int = 1_048_576


@dataclass
class BridgeStats:
    """Live counters (diagnostics; the ledger rows are the ledger)."""

    runs: int = 0
    runs_failed: int = 0
    calls_bridged: int = 0
    egress_attempts: int = 0
    kill_trips: int = 0


@dataclass
class CodeModeBridge:
    """One bridge per server process; per-run children underneath it.

    Collaborators are injectable for tests; production wiring resolves
    them lazily from the manager (the mcp_server tool handler does it).
    """

    caps: BridgeCaps = field(default_factory=BridgeCaps)
    allowlist: frozenset[str] = frozenset(STUBBABLE_READ_VERBS)
    dispatch: Dispatch | None = None
    events: EventWriter | None = None
    verbs: VerbWriter | None = None
    scanner: Scanner | None = None
    launch: SandboxLaunch | None = None
    scratch_base: Path | None = None

    def __post_init__(self) -> None:
        self.kill_switch = KillSwitch()
        self.stats = BridgeStats()
        if self.scanner is None:
            from vesma.secrets_detector import detect_secrets

            self.scanner = detect_secrets
        if self.dispatch is None:
            from vesma.mcp_server import _dispatch

            self.dispatch = _dispatch

    # ── journal helpers (non-fatal by guest contract) ────────────────────

    def _event(self, **kwargs: Any) -> None:
        writer = self.events
        if writer is None:
            return
        try:
            writer(**kwargs)
        except Exception:  # telemetry never breaks enforcement
            _LOGGER.debug("codemode: event write refused", exc_info=True)

    def _verb(self, *, verb: str, status: str, latency_ms: float) -> None:
        writer = self.verbs
        if writer is None:
            return
        try:
            writer(surface="codemode", verb=verb, status=status, latency_ms=latency_ms)
        except Exception:
            _LOGGER.debug("codemode: verb vitals write failed", exc_info=True)

    def _trip(self, run_id: str, reason_meta: str) -> None:
        """Trip the switch + the audit row (reason_meta ∈ ratified enum)."""
        self.kill_switch.trip(reason_meta)
        self.stats.kill_trips += 1
        self._event(kind="kill_switch", run_id=run_id, meta={"reason": reason_meta})

    # ── the run ───────────────────────────────────────────────────────────

    async def run(self, code: str, *, wall_time_sec: float | None = None) -> RunOutcome:
        """Execute agent code in a throwaway sandbox under ALL caps.

        Never raises into the caller: every failure becomes the
        structured envelope (§4.1 fallback seam). ``wall_time_sec``
        can only LOWER the configured cap (A-1's ≤30 s stays binding).
        """
        run_id = uuid.uuid4().hex
        wall = min(
            wall_time_sec if wall_time_sec is not None else self.caps.wall_time_sec,
            self.caps.wall_time_sec,
        )
        deadline = time.monotonic() + wall
        self.stats.runs += 1

        if self.kill_switch.tripped:
            self.stats.runs_failed += 1
            return RunOutcome(envelope=error_run(run_id, "kill_switch", "switch_tripped_earlier"))
        if not isinstance(code, str) or not code.strip():
            self.stats.runs_failed += 1
            return RunOutcome(envelope=error_run(run_id, "protocol_error", "empty_code"))

        launch = self.launch
        if launch is None:
            self.stats.runs_failed += 1
            self._event(kind="fallback", run_id=run_id, meta={"reason": "sandbox_missing"})
            return RunOutcome(envelope=error_run(run_id, "sandbox_missing", "no_runtime_config"))
        try:
            sandbox = await start_sandbox(launch, code, scratch_base=self.scratch_base)
        except SandboxUnavailableError as exc:
            self.stats.runs_failed += 1
            self._event(kind="fallback", run_id=run_id, meta={"reason": "sandbox_missing"})
            return RunOutcome(envelope=error_run(run_id, "sandbox_missing", exc.slug))
        except OSError:
            self.stats.runs_failed += 1
            self._event(kind="fallback", run_id=run_id, meta={"reason": "sandbox_missing"})
            return RunOutcome(envelope=error_run(run_id, "sandbox_missing", "spawn_failed"))

        try:
            outcome = await self._drive(sandbox, run_id, deadline)
        except BaseException:
            await self._reap(sandbox, run_id, clean=False)
            raise
        # a WELL-BEHAVED run gets a long natural-exit window (deno
        # teardown); abnormal paths reap fast — the run_reaped row then
        # means what §C-6 means: an orphan was collected
        await self._reap(sandbox, run_id, clean=outcome.envelope.status == "ok")
        cleanup_scratch(sandbox)
        return outcome

    # ── child driving ─────────────────────────────────────────────────────

    async def _drive(self, sandbox: SandboxProcess, run_id: str, deadline: float) -> RunOutcome:
        parser = FrameParser()
        buffered: deque[bytes] = deque()
        hello_done = False
        steps = 0
        final_output: Any = None
        started = time.monotonic()

        def remaining() -> float:
            return deadline - time.monotonic()

        async def read_frame() -> dict[str, Any]:
            """One strict frame inside the wall budget (EOF = fail-closed).

            The parser buffer is drained FIRST — a pipelining child
            must never deadlock behind frames it already sent.
            """
            while not buffered:
                left = remaining()
                if left <= 0:
                    raise TimeoutError("wall_time")
                chunk = await asyncio.wait_for(sandbox.stdout.read(65536), timeout=left)
                if not chunk:
                    raise ProtocolError("child_eof")
                buffered.extend(parser.feed(chunk))
            return parse_message(buffered.popleft())

        async def send(frame: dict[str, Any]) -> None:
            encoded = encode_json_frame(frame)
            sandbox.stdin.write(encoded)
            await asyncio.wait_for(sandbox.stdin.drain(), timeout=max(remaining(), 0.001))

        async def kill_now() -> None:
            """Stop the child WITHOUT masking a self-death as a bridge kill.

            Grace window first: a child FATALing under us (V8 OOM,
            SIGSEGV class) must be reaped by its own exit so the
            crash classification stays honest (§4.3 alarms); only a
            child that survives the grace gets the bridge's SIGKILL.
            """
            process = sandbox.process
            assert isinstance(process, asyncio.subprocess.Process)
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), timeout=0.25)
                except TimeoutError:
                    await kill_tree(sandbox)

        try:
            # ── hello handshake (the stubs↔bridge version pin pair) ──
            msg = await read_frame()
            if msg.get("type") != "hello":
                raise ProtocolError("first_frame_not_hello")
            from vesma.codemode_stubs import stubs_version

            validate_hello(msg, expected_stubs_version=stubs_version())
            hello_done = True
            await send({"type": "hello_ok"})

            # ── main loop ──────────────────────────────────────────────
            while True:
                msg = await read_frame()
                mtype = msg.get("type")
                if mtype == "result":
                    text = self._as_text(msg.get("value"))
                    verdict = self._inspect_outgoing(run_id, text, None)
                    if verdict is not None:
                        reason, detail = verdict
                        await kill_now()
                        self.stats.runs_failed += 1
                        return RunOutcome(envelope=error_run(run_id, reason, detail))
                    final_output = self._parse_like_child(text)
                    self._event(
                        kind="run",
                        run_id=run_id,
                        latency_ms=(time.monotonic() - started) * 1000,
                        output_chars_post_cap=len(text),
                    )
                    return RunOutcome(envelope=ok_run(run_id), output=final_output)
                if mtype != "call":
                    raise ProtocolError("unexpected_message_type")
                steps += 1
                if steps > self.caps.max_steps:
                    await kill_now()
                    self._event(kind="cap_violation", run_id=run_id)
                    self.stats.runs_failed += 1
                    return RunOutcome(envelope=error_run(run_id, "cap_violation", "steps"))
                call_id = msg.get("id")
                verb = msg.get("verb")
                args = msg.get("args")
                if (
                    not isinstance(call_id, int)
                    or not isinstance(verb, str)
                    or not isinstance(args, dict)
                ):
                    raise ProtocolError("call_frame_shape")
                if verb not in self.allowlist:
                    # A-13: an attempt outside the allowlist is a
                    # security violation — count it, record it, refuse.
                    self.stats.egress_attempts += 1
                    self._event(kind="egress_attempt", run_id=run_id, verb=verb)
                    self._trip(run_id, "kill_switch")
                    await kill_now()
                    self.stats.runs_failed += 1
                    return RunOutcome(envelope=error_run(run_id, "kill_switch", "allowlist"))
                verdict = await self._do_call(
                    sandbox, run_id, call_id, verb, args, deadline, send, kill_now
                )
                if verdict is not None:
                    reason, detail = verdict
                    self.stats.runs_failed += 1
                    return RunOutcome(envelope=error_run(run_id, reason, detail))
        except ProtocolError as exc:
            await kill_now()
            self.stats.runs_failed += 1
            detail = str(exc.args[0]) if exc.args else "protocol"
            if not hello_done:
                # never spoke the protocol — a sandbox-level failure
                # (the fail-closed fallback of §8), not a wire dispute
                self._event(kind="fallback", run_id=run_id, meta={"reason": "sandbox_missing"})
                return RunOutcome(envelope=error_run(run_id, "sandbox_missing", detail[:64]))
            self._event(kind="fallback", run_id=run_id, meta={"reason": "protocol_error"})
            return RunOutcome(envelope=error_run(run_id, "protocol_error", detail[:64]))
        except TimeoutError:
            await kill_now()
            self._event(kind="cap_violation", run_id=run_id)
            self.stats.runs_failed += 1
            return RunOutcome(envelope=error_run(run_id, "cap_violation", "wall_time"))
        except Exception:
            await kill_now()
            self._event(kind="fallback", run_id=run_id, meta={"reason": "internal"})
            self.stats.runs_failed += 1
            _LOGGER.exception("codemode: bridge internal failure run_id=%s", run_id)
            return RunOutcome(envelope=error_run(run_id, "internal", "bridge_exception"))

    # ── one allowlisted call ──────────────────────────────────────────────

    async def _do_call(
        self,
        sandbox: SandboxProcess,
        run_id: str,
        call_id: int,
        verb: str,
        args: dict[str, Any],
        deadline: float,
        send: Callable[[dict[str, Any]], Awaitable[None]],
        kill_now: Callable[[], Awaitable[None]],
    ) -> tuple[str, str] | None:
        """Bridge ONE call; returns ``(reason, detail)`` to abort the run."""
        assert self.dispatch is not None
        dispatch = self.dispatch
        t0 = time.monotonic()
        remaining = deadline - t0
        if remaining <= 0:
            return "cap_violation", "wall_time"
        timeout = min(self.caps.per_call_timeout_sec, remaining)

        def _in_thread() -> Any:
            result = dispatch(verb, args)
            if asyncio.iscoroutine(result):
                # the dispatch layer is async; inside the worker thread
                # it needs its own loop (fresh, throwaway — like the run)
                return asyncio.run(result)
            return result

        try:
            raw = await asyncio.wait_for(asyncio.to_thread(_in_thread), timeout=timeout)
        except TimeoutError:
            # The host thread runs to completion (Python cannot kill
            # threads — documented module limitation); the RUN still
            # aborts and the child is reaped (A-4 semantics).
            await kill_now()
            self._event(kind="cap_violation", run_id=run_id, verb=verb)
            self._verb(verb=verb, status="error", latency_ms=(time.monotonic() - t0) * 1000)
            return "cap_violation", "per_call_timeout"
        except Exception as exc:
            # The TOOL failed — that is data back to the code (the
            # direct path renders an error string too); bounded slug:
            # the exception CLASS name only, never its text (no store
            # paths, no internals across the boundary).
            latency = (time.monotonic() - t0) * 1000
            self._verb(verb=verb, status="error", latency_ms=latency)
            self._event(
                kind="tool_call",
                run_id=run_id,
                verb=verb,
                latency_ms=latency,
                output_chars_post_cap=0,
            )
            try:
                await send(
                    {
                        "type": "call_result",
                        "id": call_id,
                        "ok": False,
                        "value": type(exc).__name__,
                    }
                )
            except (ProtocolError, ConnectionError, OSError, ValueError):
                return "protocol_error", "respond_failed"
            return None
        latency = (time.monotonic() - t0) * 1000
        text = raw if isinstance(raw, str) else json.dumps(raw, default=str, ensure_ascii=False)
        verdict = self._inspect_outgoing(run_id, text, verb)
        if verdict is not None:
            await kill_now()
            self._verb(verb=verb, status="error", latency_ms=latency)
            return verdict
        self._verb(verb=verb, status="ok", latency_ms=latency)
        self._event(
            kind="tool_call",
            run_id=run_id,
            verb=verb,
            latency_ms=latency,
            output_chars_post_cap=len(text),
        )
        self.stats.calls_bridged += 1
        try:
            await send({"type": "call_result", "id": call_id, "ok": True, "value": text})
        except (ProtocolError, ConnectionError, OSError, ValueError):
            return "protocol_error", "respond_failed"
        return None

    # ── outgoing inspection (scan + cap) ──────────────────────────────────

    def _inspect_outgoing(self, run_id: str, text: str, verb: str | None) -> tuple[str, str] | None:
        """Caps + fail-closed scan on text leaving the sandbox path.

        Returns ``(envelope_reason, detail)`` when the run must abort
        (journal rows already recorded), ``None`` when clean.
        """
        if len(text) > self.caps.max_output_chars:
            self._event(
                kind="cap_violation",
                run_id=run_id,
                verb=verb,
                output_chars_post_cap=len(text),
            )
            return "cap_violation", "output_cap"
        assert self.scanner is not None
        findings = self.scanner(text)
        if findings:
            # A-3 fail-closed AND A-13: ANY scan_refuse trips the switch.
            count = len(findings) if hasattr(findings, "__len__") else 1
            self._event(kind="scan_refuse", run_id=run_id, verb=verb, scan_redactions=count)
            self._trip(run_id, "scan_refuse")
            return "scan_refuse", str(verb or "result")
        return None

    def _as_text(self, value: Any) -> str:
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

    def _parse_like_child(self, text: str) -> Any:
        """Mirror the stub client: JSON when parseable, raw text otherwise."""
        try:
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return text

    # ── reaping ───────────────────────────────────────────────────────────

    async def _reap(self, sandbox: SandboxProcess, run_id: str, *, clean: bool) -> None:
        """Reap the child on EVERY path; classify; alarm on native crash."""
        process = sandbox.process
        assert isinstance(process, asyncio.subprocess.Process)
        if process.returncode is None:
            # grace window: a self-dying child (native crash!) must
            # classify as such — only kill what survives the grace
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0 if clean else 0.25)
            except TimeoutError:
                await kill_tree(sandbox)
        rc = process.returncode if process.returncode is not None else -9
        bridge_killed = bool(getattr(sandbox, "bridge_killed", False))
        # drain a bounded stderr tail for the operator log (never model-visible)
        try:
            stderr = process.stderr
            if stderr is not None and not stderr.at_eof():
                tail = await asyncio.wait_for(stderr.read(4096), timeout=0.5)
                sandbox._stderr_tail = tail.decode("utf-8", "replace")[-2048:]
        except Exception:
            sandbox._stderr_tail = ""
        klass = classify_exit(rc, bridge_killed=bridge_killed)
        if klass == "native_crash":
            # §4.3 security alarm — event + trip; the run's envelope was
            # already returned, the NEXT run is refused by the switch.
            self._event(kind="native_crash", run_id=run_id)
            self._trip(run_id, "kill_switch")
            _LOGGER.error(
                "codemode: native_crash run_id=%s rc=%s — kill switch tripped", run_id, rc
            )
        elif klass != "clean":
            self._event(kind="run_reaped", run_id=run_id)


__all__ = [
    "BridgeCaps",
    "BridgeStats",
    "CodeModeBridge",
    "KillSwitch",
    "RunOutcome",
]
