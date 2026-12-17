"""CodeMode waves 1+2 — the host bridge: the ONLY enforcement point.

Everything the ratified contract puts on layer 4 lives here and
nowhere else (spec §4.1 «мост = ЕДИНСТВЕННАЯ точка принуждения»,
cascade review §A.2):

* **allowlist, default-DENY** — the closed phase-1 read-verb set
  (:data:`vesma.codemode.STUBBABLE_READ_VERBS`) plus the
  change-controlled phase-2 mutation set
  (:data:`vesma.codemode.STUBBABLE_MUTATION_VERBS`); a call outside
  the set is an ``egress_attempt``-class violation that TRIPS THE KILL
  SWITCH (A-13: «попытка egress/вызова вне allowlist»). The kill-switch
  latch row carries the envelope class in ``reason`` AND the granular
  stop slug in ``stop_reason`` (``egress_attempt`` / ``scan_refuse`` /
  ``native_crash`` / ``journal_missing``) — the wave-2 review minor (b);
* **sandbox-surface arg drops** — :data:`vesma.codemode.MUTATION_ARG_DROPS`
  enforced ON THE WIRE (the runner exposes the host client globally, so
  the stub cut alone is not enforcement): e.g. a ``vesma_workflow`` call
  carrying ``force`` is an egress-class violation (spec §4.2 «set БЕЗ
  force»);
* **the mutation invariant M5 (A-12)** — every mutation from the
  sandbox rides the ONE dispatch path into the normal API (mint
  protection lives server-side in ``MemoryManager``/the tool layer,
  the #432 strip class) AND gets its ``tool_call`` journal row. The
  conjunction is ENFORCED, not assumed: if the journal write fails on
  a legal mutation path, the bridge trips the kill switch
  (``stop_reason="journal_missing"``) and refuses the result — a
  mutation without its ledger line is an incident, per spec §4.3
  «провалившаяся mint или отсутствие журнала = инцидент»;
* **caps** — wall-time (A-1), per-call timeouts, a step budget, the
  output-volume cap (``hooks.max_output_chars``), the batch-op budget;
  ANY cap exceeded interrupts the run with the structured
  «executed partially» envelope (A-4). Wave-2 partiality: the tool
  result carries WHAT the run managed to do (``partial.executed`` —
  per-call verb/ok/cached entries for every call answered before the
  abort); the ledger rows stay the durable record;
* **the idempotency cache (the anti-zombie rule)** — «verb+args → the
  same answer»: identical calls are answered from a bounded in-bridge
  TTL cache instead of re-executing (the zombie-repeat economy of
  M6). Cacheable = the read verbs + mutations whose semantics allow
  it (deterministic/pure payloads; ``vesma_add``/``vesma_save_context``
  and lock/state-changing calls are NEVER cached). Entries remember
  the producing run_id; a run that ends NOT-ok gets its MUTATION
  cache entries invalidated (the dispatch thread may still land the
  write after the abort — an untrusted partial must not be served).
  Served entries are re-scanned fail-closed like fresh bytes;
* **the M6 corridor autostop** — ``cap_overrun`` + in-run zombie
  repeats are counted into a sliding-window guard; breaching the
  window threshold STOPS THE EXECUTION STAGE (a POLICY stop —
  fallback envelopes with ``stop_reason="m6_stage_stop"``, reset =
  process restart). Deliberately NOT the security kill switch: M6 is
  a corridor (policy pathology), not an alarm. Thresholds are DRAFT
  config values — the real numbers return to the owner after the
  shadow line (prereg rule);
* **partiality + reaping (A-4 full taxonomy)** — per-call dispatch
  runs in a worker thread Python cannot kill: a call interrupted by a
  timeout leaves a thread that may STILL complete its effect. Wave-2
  journaling: a mutation whose dispatch outlives its run lands a
  ``tool_call`` row with ``meta.late=true`` (the ledger stays the
  truth of what executed). The orphan janitor
  (:meth:`CodeModeBridge.reap_orphaned_runs`) collects leaked scratch
  trees (attributed via the scratch ``run_id`` file) and over-age
  live children, journaling ``run_reaped`` per collected run_id;
* **the batch envelope (the «1-3 messages» server half)** —
  :meth:`CodeModeBridge.run_batch` accepts a package of
  ``{verb, args}`` operations, executes each through the SAME
  enforcement path (allowlist, arg drops, caps, scan, cache, M5
  journal), and returns ``{status, reason, run_id, detail, summary,
  results}`` where ``summary = {total, ok, failed, cached}`` and
  ``results[i] = {verb, ok, value|error, cached}``. Per-op tool
  failures do NOT abort the batch (data, like sandbox tool errors);
  security/cap violations abort it with the results-so-far attached
  (partiality inline). THIS PARAGRAPH IS THE HARNESS-SEAM CONTRACT:
  the format is documented for the harness spec (its zone is NOT
  edited — coordination goes through the project:vesma store);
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
  (``native_crash``) and trips the switch (§4.3 alarms).

Dispatch goes DIRECTLY to the tool argument-handling layer
(``mcp_server._dispatch``) — the MCP protocol hop (its TextContent
wrapping, heartbeat injection and MCP-plane verb vitals) is bypassed;
this module records its own vitals with ``surface="codemode"`` so the
sandbox provenance stays honest and separable. Parity with the direct
MCP path is a TESTED invariant on every phase-1 verb AND (wave 2, on
an isolated store fixture) the mutation verbs for SUCCESS results
(ids normalised); tool-call FAILURES are deliberately NOT byte-parity
surfaces — the bridge answers with a bounded exception-class slug,
never the exception text (no store paths, no internals across the
boundary).

Timing limits this module documents honestly:

* a per-call timeout interrupts the RUN and reaps the child, but the
  host-side dispatch thread (plain Python) runs to completion and its
  result is discarded — a thread cannot be killed; the cap still
  bounds what the SANDBOX sees, and (wave 2) a mutation landing late
  is journaled with ``meta.late=true``;
* A-1's «wall-time ≤ 30 s» binding: the tool-level ``wall_time_sec``
  ARGUMENT is clamped to ``min(arg, caps.wall_time_sec)`` — the
  CONFIGURED cap is the ceiling and the ONLY constant; «30 s» in A-1
  is the ratified START VALUE of that config cap
  (``codemode.wall_time_sec``), not a second limit (wave-2 review
  minor (g));
* the abort-path kill grace stays 0.25 s (wave-2 review minor (v),
  DECIDED — lengthening rejected): lengthening would delay EVERY cap
  abort (the common path — the child is usually mid-computation
  there) to guard a rare overlap (a native death slower than the
  grace AND coincident with an abort); signal delivery + V8 FATAL
  teardown is kernel-fast in practice, and the overlap case still
  leaves a ``bridge_kill`` row WITH the bounded stderr tail for
  operator forensics — reviewable, never silent.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vesma.codemode import (
    MUTATION_ARG_DROPS,
    STUBBABLE_MUTATION_VERBS,
    STUBBABLE_READ_VERBS,
    CodeRunResult,
    error_run,
    ok_run,
)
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


class BridgeStateError(RuntimeError):
    """An internal bridge enforcement invariant is broken.

    Raised INSTEAD of a bare ``assert`` on the enforcement paths (the
    CI bandit B101 fix): asserts vanish under ``python -O`` and an
    enforcement path must fail closed and LOUD. Reaching one of these
    is a coding error (a mis-wired bridge — ``cache``/``guard``/
    ``scanner``/``dispatch`` lost, or a wrong child-process handle),
    never an expected condition — the raise is deliberately the alarm
    and surfaces as the ``internal`` envelope where the run paths
    catch it.
    """


@dataclass
class RunOutcome:
    """What one run leaves behind — envelope plus the (data) output.

    ``partial`` (wave 2, A-4 full taxonomy) is present ONLY on runs
    that executed at least one call AND did not finish clean:
    ``{"note": "executed_partially", "executed": [{verb, ok, cached}…]}``
    — what the run managed to do before the abort. The handler adds it
    to the serialized envelope as an ADDITIVE key (the fixed four-key
    envelope shape of :class:`CodeRunResult` stays untouched).
    """

    envelope: CodeRunResult
    output: Any = None
    partial: dict[str, Any] | None = None


@dataclass
class BatchOpResult:
    """One operation's outcome inside a batch envelope."""

    verb: str
    ok: bool
    value: Any = None  # parsed JSON value on ok
    error: str = ""  # the exception-class slug on failure
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"verb": self.verb, "ok": self.ok, "cached": self.cached}
        if self.ok:
            out["value"] = self.value
        else:
            out["error"] = self.error
        return out


@dataclass
class BatchOutcome:
    """The batch envelope (the «1-3 messages» server half).

    THE HARNESS-SEAM CONTRACT (see the module docstring): ``results``
    rides every outcome (results-so-far on abort — partiality inline);
    ``summary`` counts ``total``/``ok``/``failed``/``cached``.
    """

    envelope: CodeRunResult
    results: list[BatchOpResult] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = self.envelope.to_dict()
        out["summary"] = dict(self.summary)
        out["results"] = [r.to_dict() for r in self.results]
        return out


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


class StageGuard:
    """The M6 corridor autostop: sliding-window policy counters.

    Counts ``cap`` (any cap-aborted run) and ``zombie`` (an in-run
    repeat of the SAME verb+args key — a loop inside one program;
    cross-run idempotency-cache hits are the system WORKING, savings —
    deliberately not guard input) over a sliding window; breaching a
    threshold stops the stage. THIS IS A POLICY STOP (corridor class),
    never the security kill switch; reset = process restart; the
    thresholds are DRAFT config values pending the post-shadow owner
    package.
    """

    def __init__(
        self,
        *,
        cap_overrun_max_per_window: int,
        zombie_max_per_window: int,
        window_sec: float,
    ) -> None:
        self.cap_overrun_max_per_window = cap_overrun_max_per_window
        self.zombie_max_per_window = zombie_max_per_window
        self.window_sec = window_sec
        self.stopped = False
        self._events: deque[tuple[float, str]] = deque()

    def record(self, kind: str, *, now: float | None = None) -> bool:
        """One counter event; True when the guard JUST stopped."""
        ts = time.monotonic() if now is None else now
        self._events.append((ts, kind))
        self._prune(ts)
        kind_max = self.cap_overrun_max_per_window if kind == "cap" else self.zombie_max_per_window
        count = sum(1 for _, k in self._events if k == kind)
        if count > kind_max:
            was = self.stopped
            self.stopped = True
            return not was  # only the STOPPING record reports True
        return False

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_sec
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    @property
    def window_events(self) -> int:
        return len(self._events)


class IdempotencyCache:
    """The anti-zombie cache: «verb+args → the same answer».

    In-bridge, bounded, TTL'd, loop-thread-only (no lock needed: every
    access happens on the event loop — the dispatch threads never
    touch it). Entries carry the producing run_id and the mutation
    flag so a run that ends NOT-ok can have its MUTATION entries
    invalidated: the abandoned dispatch thread may still land the
    write after the abort, and a cache entry backed by an effect we
    cannot vouch for must never be served (the partiality rule).
    """

    def __init__(self, *, ttl_sec: float, max_entries: int) -> None:
        self.ttl_sec = ttl_sec
        self.max_entries = max_entries
        self._entries: dict[str, tuple[float, str, str, bool]] = {}

    @property
    def enabled(self) -> bool:
        return self.ttl_sec > 0 and self.max_entries > 0

    def lookup(self, key: str, *, now: float | None = None) -> str | None:
        if not self.enabled:
            return None
        ts = time.monotonic() if now is None else now
        entry = self._entries.get(key)
        if entry is None:
            return None
        created, text, _rid, _mut = entry
        if ts - created > self.ttl_sec:
            del self._entries[key]
            return None
        return text

    def store(self, key: str, text: str, *, run_id: str, mutation: bool) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        self._entries[key] = (now, text, run_id, mutation)
        while len(self._entries) > self.max_entries:
            oldest = next(iter(self._entries))
            del self._entries[oldest]

    def invalidate_run(self, run_id: str, *, mutations_only: bool = True) -> int:
        """Drop entries produced by a run (MUTATION entries by default).

        Read entries produced by an aborted run remain: a read is data,
        its answer was already scanned and is vouchable; a mutation is
        not — the late dispatch thread may land it after the abort.
        """
        dead: list[str] = []
        for key, (_created, _text, rid, mut) in self._entries.items():
            if rid == run_id and (mut or not mutations_only):
                dead.append(key)
        for key in dead:
            del self._entries[key]
        return len(dead)

    def __len__(self) -> int:
        return len(self._entries)


def cache_key(verb: str, args: dict[str, Any]) -> str:
    """The canonical idempotency key (deterministic; sha256-bound).

    ``sort_keys`` makes the key order-insensitive; ``default=str``
    matches the bridge's serialisation of non-JSON arg values.
    """
    canonical = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(f"{verb}\x00{canonical}".encode()).hexdigest()


def mutation_cacheable(verb: str, args: dict[str, Any]) -> bool:
    """The wave-2 cache policy for MUTATION verbs (reads: always yes).

    Cacheable = the payload is deterministic/pure:

    * ``vesma_compress`` — content-addressed (sha256 identity), the
      SAME text maps to the SAME marker: naturally idempotent;
    * ``vesma_usage_report`` — a deterministic report; caching prevents
      zombie duplicate metric rows;
    * ``vesma_filter`` — a deterministic projection (the same short
      staleness window as the read verbs);
    * ``vesma_workflow`` — NEVER, any action. A ``set`` transitions live
      state, and ``get``/``history`` read that SAME live state: a cached
      read served after a later transition would report the stale
      pre-transition status/lock (the set/get readback divergence, card
      86ad907a — the cache and the store read as two different sources
      of truth). Workflow reads are cheap point SELECTs; they always
      dispatch fresh;
    * ``vesma_tags`` — ONLY with an EXPLICIT truthy ``dry_run`` (a
      pure preview); omitted/false = a real write: never cached;
    * ``vesma_add`` / ``vesma_save_context`` — each call creates a new
      row: never cached (a replay must stay visible in the ledger).
    """
    if verb in STUBBABLE_READ_VERBS:
        return True
    if verb in ("vesma_compress", "vesma_usage_report", "vesma_filter"):
        return True
    if verb == "vesma_workflow":
        return False
    if verb == "vesma_tags":
        return args.get("dry_run") is True
    return False


@dataclass
class BridgeCaps:
    """The enforced cap set (A-1; config values land via the tool layer)."""

    wall_time_sec: float = 30.0
    per_call_timeout_sec: float = 10.0
    max_steps: int = 200
    max_output_chars: int = 1_048_576
    max_batch_ops: int = 50


@dataclass
class BridgeStats:
    """Live counters (diagnostics; the ledger rows are the ledger)."""

    runs: int = 0
    runs_failed: int = 0
    calls_bridged: int = 0
    egress_attempts: int = 0
    kill_trips: int = 0
    cache_hits: int = 0
    zombie_repeats: int = 0
    cap_overruns: int = 0
    late_mutations: int = 0
    batch_ops_executed: int = 0


@dataclass
class _RunCtx:
    """Per-run enforcement state (sandbox runs AND batches share it)."""

    run_id: str
    deadline: float = 0.0
    seen: dict[str, int] = field(default_factory=dict)
    executed: list[dict[str, Any]] = field(default_factory=list)
    is_batch: bool = False


@dataclass
class _CallAnswer:
    """The internal verdict of ONE bridged call."""

    ok: bool
    text: str = ""
    error_slug: str = ""
    cached: bool = False
    abort: tuple[str, str] | None = None  # (envelope_reason, detail)


@dataclass
class CodeModeBridge:
    """One bridge per server process; per-run children underneath it.

    Collaborators are injectable for tests; production wiring resolves
    them lazily from the manager (the mcp_server tool handler does it).
    """

    caps: BridgeCaps = field(default_factory=BridgeCaps)
    #: The wave-2 allowlist: the closed read set + the change-controlled
    #: mutation set (one source of truth in :mod:`vesma.codemode`; the
    #: excluded classes — delete/watch/network/file/internal — stay out
    #: by construction).
    allowlist: frozenset[str] = frozenset(STUBBABLE_READ_VERBS | STUBBABLE_MUTATION_VERBS)
    dispatch: Dispatch | None = None
    events: EventWriter | None = None
    verbs: VerbWriter | None = None
    scanner: Scanner | None = None
    launch: SandboxLaunch | None = None
    scratch_base: Path | None = None
    cache: IdempotencyCache | None = None
    guard: StageGuard | None = None

    def __post_init__(self) -> None:
        self.kill_switch = KillSwitch()
        self.stats = BridgeStats()
        self._live_runs: dict[str, SandboxProcess] = {}
        self._last_sweep: float = 0.0
        if self.cache is None:
            self.cache = IdempotencyCache(ttl_sec=120.0, max_entries=256)
        if self.guard is None:
            self.guard = StageGuard(
                cap_overrun_max_per_window=20,
                zombie_max_per_window=10,
                window_sec=300.0,
            )
        if self.scanner is None:
            from vesma.secrets_detector import detect_secrets

            self.scanner = detect_secrets
        if self.dispatch is None:
            from vesma.mcp_server import _dispatch

            self.dispatch = _dispatch

    # ── journal helpers (non-fatal by guest contract) ────────────────────

    def _event(self, **kwargs: Any) -> bool:
        """Write one ledger row; False when the write FAILED (the M5
        mutation path treats False as an incident, reads proceed)."""
        writer = self.events
        if writer is None:
            return False
        try:
            writer(**kwargs)
        except Exception:  # telemetry never breaks enforcement
            _LOGGER.debug("codemode: event write refused", exc_info=True)
            return False
        return True

    def _verb(self, *, verb: str, status: str, latency_ms: float) -> None:
        writer = self.verbs
        if writer is None:
            return
        try:
            writer(surface="codemode", verb=verb, status=status, latency_ms=latency_ms)
        except Exception:
            _LOGGER.debug("codemode: verb vitals write failed", exc_info=True)

    def _trip(self, run_id: str, stop_reason: str) -> None:
        """Trip the switch + the audit row.

        ``reason`` stays the envelope class (the born-final C5 domain);
        ``stop_reason`` is the GRANULAR slug (wave-2 minor (b)) —
        which mechanism exactly tripped: ``egress_attempt`` /
        ``scan_refuse`` / ``native_crash`` / ``journal_missing``.
        """
        self.kill_switch.trip(stop_reason)
        self.stats.kill_trips += 1
        self._event(
            kind="kill_switch",
            run_id=run_id,
            meta={"reason": "kill_switch", "stop_reason": stop_reason},
        )

    def _record_cap(self, run_id: str, verb: str | None = None, **extra: Any) -> None:
        """Journal a cap_violation + count it into the M6 guard."""
        self.stats.cap_overruns += 1
        self._event(kind="cap_violation", run_id=run_id, verb=verb, **extra)
        if self.guard is None:
            raise BridgeStateError("stage guard missing — bridge mis-wired")
        if self.guard.record("cap"):
            _LOGGER.error("codemode: M6 stage stop (cap_overrun) run_id=%s", run_id)

    def _record_zombie(self, ctx: _RunCtx) -> None:
        """An in-run repeat of the same verb+args key — M6 zombie signal."""
        self.stats.zombie_repeats += 1
        if self.guard is None:
            raise BridgeStateError("stage guard missing — bridge mis-wired")
        if self.guard.record("zombie"):
            _LOGGER.error("codemode: M6 stage stop (zombie_repeats) run_id=%s", ctx.run_id)

    # ── the run ───────────────────────────────────────────────────────────

    def _preflight_refusal(self, run_id: str) -> RunOutcome | None:
        """Kill-switch / stage-guard / policy refusals (no child spawn)."""
        if self.kill_switch.tripped:
            return RunOutcome(envelope=error_run(run_id, "kill_switch", "switch_tripped_earlier"))
        if self.guard is None:
            raise BridgeStateError("stage guard missing — bridge mis-wired")
        if self.guard.stopped:
            self._event(
                kind="fallback",
                run_id=run_id,
                meta={"reason": "sandbox_missing", "stop_reason": "m6_stage_stop"},
            )
            return RunOutcome(envelope=error_run(run_id, "sandbox_missing", "m6_stage_stop"))
        return None

    def _maybe_sweep(self) -> None:
        """Opportunistic orphan janitor (throttled to once a minute)."""
        now = time.monotonic()
        if now - self._last_sweep < 60.0:
            return
        self._last_sweep = now
        try:
            self.reap_orphaned_runs()
        except Exception:  # the janitor never breaks the run path
            _LOGGER.debug("codemode: orphan sweep failed", exc_info=True)

    async def run(self, code: str, *, wall_time_sec: float | None = None) -> RunOutcome:
        """Execute agent code in a throwaway sandbox under ALL caps.

        Never raises into the caller: every failure becomes the
        structured envelope (§4.1 fallback seam). ``wall_time_sec``
        is clamped to ``min(arg, caps.wall_time_sec)`` — the configured
        cap is the ceiling (A-1's «≤30 s» is that cap's ratified start
        value; see the module docstring, minor (g)).
        """
        run_id = uuid.uuid4().hex
        wall = min(
            wall_time_sec if wall_time_sec is not None else self.caps.wall_time_sec,
            self.caps.wall_time_sec,
        )
        deadline = time.monotonic() + wall
        self.stats.runs += 1
        self._maybe_sweep()

        refusal = self._preflight_refusal(run_id)
        if refusal is not None:
            self.stats.runs_failed += 1
            return refusal
        if not isinstance(code, str) or not code.strip():
            self.stats.runs_failed += 1
            return RunOutcome(envelope=error_run(run_id, "protocol_error", "empty_code"))

        launch = self.launch
        if launch is None:
            self.stats.runs_failed += 1
            self._event(kind="fallback", run_id=run_id, meta={"reason": "sandbox_missing"})
            return RunOutcome(envelope=error_run(run_id, "sandbox_missing", "no_runtime_config"))
        try:
            sandbox = await start_sandbox(
                launch, code, scratch_base=self.scratch_base, run_id=run_id
            )
        except SandboxUnavailableError as exc:
            self.stats.runs_failed += 1
            self._event(kind="fallback", run_id=run_id, meta={"reason": "sandbox_missing"})
            return RunOutcome(envelope=error_run(run_id, "sandbox_missing", exc.slug))
        except OSError:
            self.stats.runs_failed += 1
            self._event(kind="fallback", run_id=run_id, meta={"reason": "sandbox_missing"})
            return RunOutcome(envelope=error_run(run_id, "sandbox_missing", "spawn_failed"))

        self._live_runs[run_id] = sandbox
        ctx = _RunCtx(run_id=run_id, deadline=deadline)
        outcome: RunOutcome | None = None
        try:
            outcome = await self._drive(sandbox, ctx)
        finally:
            # EVERY path reaps the child AND deletes the scratch —
            # including CancelledError/KeyboardInterrupt (the wave-2
            # review minor (a): the scratch must not outlive its run).
            clean = outcome is not None and outcome.envelope.status == "ok"
            await self._reap(sandbox, run_id, clean=clean)
            cleanup_scratch(sandbox)
            self._live_runs.pop(run_id, None)
            if outcome is not None and outcome.envelope.status != "ok":
                # Partiality cache rule: a not-ok run's MUTATION entries
                # are untrusted (the dispatch thread may land the write
                # after the abort) — drop them; reads stay servable.
                if self.cache is None:
                    raise BridgeStateError("idempotency cache missing — bridge mis-wired")
                self.cache.invalidate_run(run_id, mutations_only=True)
        if outcome is not None and ctx.executed and outcome.envelope.status != "ok":
            outcome.partial = {
                "note": "executed_partially",
                "executed": list(ctx.executed),
            }
        if outcome is None:
            raise BridgeStateError("_drive returned no outcome")
        return outcome

    # ── child driving ─────────────────────────────────────────────────────

    async def _drive(self, sandbox: SandboxProcess, ctx: _RunCtx) -> RunOutcome:
        run_id = ctx.run_id
        parser = FrameParser()
        buffered: deque[bytes] = deque()
        hello_done = False
        steps = 0
        final_output: Any = None
        started = time.monotonic()

        def remaining() -> float:
            return ctx.deadline - time.monotonic()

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
            (The 0.25 s abort grace is a DECIDED wave-2 review minor
            (v) — kept, see the module docstring.)
            """
            process = sandbox.process
            if not isinstance(process, asyncio.subprocess.Process):
                raise BridgeStateError("SandboxProcess built without a real subprocess handle")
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
                    self._record_cap(run_id)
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
                answer = await self._bridge_call(ctx, verb, args, stop=kill_now)
                if answer.abort is not None:
                    reason, detail = answer.abort
                    self.stats.runs_failed += 1
                    return RunOutcome(envelope=error_run(run_id, reason, detail))
                try:
                    if answer.ok:
                        await send(
                            {
                                "type": "call_result",
                                "id": call_id,
                                "ok": True,
                                "value": answer.text,
                            }
                        )
                    else:
                        await send(
                            {
                                "type": "call_result",
                                "id": call_id,
                                "ok": False,
                                "value": answer.error_slug,
                            }
                        )
                except (ProtocolError, ConnectionError, OSError, ValueError):
                    self.stats.runs_failed += 1
                    return RunOutcome(
                        envelope=error_run(run_id, "protocol_error", "respond_failed")
                    )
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
            self._record_cap(run_id)
            self.stats.runs_failed += 1
            return RunOutcome(envelope=error_run(run_id, "cap_violation", "wall_time"))
        except Exception:
            await kill_now()
            self._event(kind="fallback", run_id=run_id, meta={"reason": "internal"})
            self.stats.runs_failed += 1
            _LOGGER.exception("codemode: bridge internal failure run_id=%s", run_id)
            return RunOutcome(envelope=error_run(run_id, "internal", "bridge_exception"))

    # ── ONE bridged call (sandbox wire AND batch share this path) ─────────

    async def _bridge_call(
        self,
        ctx: _RunCtx,
        verb: str,
        args: dict[str, Any],
        *,
        stop: Callable[[], Awaitable[None]],
    ) -> _CallAnswer:
        """Enforce + execute ONE call; NEVER touches the wire framing.

        The M5/A-12 path for mutations, the cache path for idempotent
        repeats, the scan/cap path for every answer. ``stop`` is the
        caller's child-stopper (kill_now for sandbox runs; a no-op for
        batches — nothing to kill there).
        """
        run_id = ctx.run_id

        # ── in-run zombie detection (M6): the SAME verb+args requested
        # again within ONE run is a loop — count it (cache hits ACROSS
        # runs are savings, not pathology; see StageGuard).
        key = cache_key(verb, args)
        ctx.seen[key] = ctx.seen.get(key, 0) + 1
        if ctx.seen[key] > 1:
            self._record_zombie(ctx)

        # ── allowlist (default-DENY) + sandbox-surface arg drops ──────
        if verb not in self.allowlist:
            # A-13: an attempt outside the allowlist is a security
            # violation — count it, record it, refuse.
            self.stats.egress_attempts += 1
            self._event(kind="egress_attempt", run_id=run_id, verb=verb)
            self._trip(run_id, "egress_attempt")
            await stop()
            return _CallAnswer(ok=False, abort=("kill_switch", "allowlist"))
        dropped = MUTATION_ARG_DROPS.get(verb, frozenset())
        if dropped and any(k in args for k in dropped):
            # The stub cut is DX; THIS is enforcement — a dropped arg
            # on the wire is the same egress-class violation (the
            # runner exposes the host client globally; hostile code
            # can bypass the stubs, never the bridge).
            self.stats.egress_attempts += 1
            self._event(kind="egress_attempt", run_id=run_id, verb=verb)
            self._trip(run_id, "egress_attempt")
            await stop()
            return _CallAnswer(ok=False, abort=("kill_switch", "sandbox_arg_drop"))

        is_mutation = verb in STUBBABLE_MUTATION_VERBS

        # ── idempotency cache (the anti-zombie rule) ───────────────────
        if self.cache is None:
            raise BridgeStateError("idempotency cache missing — bridge mis-wired")
        cacheable = mutation_cacheable(verb, args) if is_mutation else True
        if cacheable:
            hit = self.cache.lookup(key)
            if hit is not None:
                # re-scan the cached bytes fail-closed (defense in
                # depth; the bytes already passed once — the scan is
                # cheap and the posture is fail-closed, not assume)
                verdict = self._inspect_outgoing(run_id, hit, verb)
                if verdict is not None:
                    await stop()
                    reason, detail = verdict
                    return _CallAnswer(ok=False, abort=(reason, detail))
                self.stats.cache_hits += 1
                self.stats.calls_bridged += 1
                self._verb(verb=verb, status="ok", latency_ms=0.0)
                self._event(
                    kind="tool_call",
                    run_id=run_id,
                    verb=verb,
                    latency_ms=0.0,
                    output_chars_post_cap=len(hit),
                    meta={"cached": True},
                )
                ctx.executed.append({"verb": verb, "ok": True, "cached": True})
                return _CallAnswer(ok=True, text=hit, cached=True)

        # ── dispatch (worker thread; the bridge loop stays async) ─────
        if self.dispatch is None:
            raise BridgeStateError("dispatch layer missing — bridge mis-wired")
        dispatch = self.dispatch
        t0 = time.monotonic()
        remaining = ctx.deadline - t0
        if remaining <= 0:
            self._record_cap(run_id, verb)
            return _CallAnswer(ok=False, abort=("cap_violation", "wall_time"))
        timeout = min(self.caps.per_call_timeout_sec, remaining)

        def _in_thread() -> Any:
            result = dispatch(verb, args)
            if asyncio.iscoroutine(result):
                # the dispatch layer is async; inside the worker thread
                # it needs its own loop (fresh, throwaway — like the run)
                return asyncio.run(result)
            return result

        task = asyncio.ensure_future(asyncio.to_thread(_in_thread))
        try:
            done, _pending = await asyncio.wait({task}, timeout=timeout)
        except asyncio.CancelledError:
            # the RUN dies; the THREAD may still land its effect — the
            # late-completion callback keeps the mutation ledger honest
            task.add_done_callback(
                lambda t: self._on_late_completion(
                    t, run_id=run_id, verb=verb, is_mutation=is_mutation, t0=t0
                )
            )
            raise
        if task not in done:
            # per-call timeout: the host thread runs to completion
            # (Python cannot kill threads — documented module
            # limitation); the RUN aborts, the child is stopped, and a
            # MUTATION landing late is journaled via the callback.
            task.add_done_callback(
                lambda t: self._on_late_completion(
                    t, run_id=run_id, verb=verb, is_mutation=is_mutation, t0=t0
                )
            )
            await stop()
            self._record_cap(run_id, verb)
            self._verb(verb=verb, status="error", latency_ms=(time.monotonic() - t0) * 1000)
            return _CallAnswer(ok=False, abort=("cap_violation", "per_call_timeout"))

        try:
            raw = task.result()
        except Exception as exc:
            # The TOOL failed — that is data back to the code (the
            # direct path renders an error string too); bounded slug:
            # the exception CLASS name only, never its text (no store
            # paths, no internals across the boundary).
            latency = (time.monotonic() - t0) * 1000
            journaled = self._event(
                kind="tool_call",
                run_id=run_id,
                verb=verb,
                latency_ms=latency,
                output_chars_post_cap=0,
            )
            self._verb(verb=verb, status="error", latency_ms=latency)
            if is_mutation and not journaled:
                # M5 conjunction: a mutation WITHOUT its journal line is
                # an incident — fail closed (the ledger is the proof a
                # mutation was legitimate).
                self._trip(run_id, "journal_missing")
                return _CallAnswer(ok=False, abort=("kill_switch", "journal_missing"))
            ctx.executed.append({"verb": verb, "ok": False, "cached": False})
            return _CallAnswer(ok=False, error_slug=type(exc).__name__)

        latency = (time.monotonic() - t0) * 1000
        text = raw if isinstance(raw, str) else json.dumps(raw, default=str, ensure_ascii=False)
        verdict = self._inspect_outgoing(run_id, text, verb)
        if verdict is not None:
            await stop()
            self._verb(verb=verb, status="error", latency_ms=latency)
            reason, detail = verdict
            return _CallAnswer(ok=False, abort=(reason, detail))
        journaled = self._event(
            kind="tool_call",
            run_id=run_id,
            verb=verb,
            latency_ms=latency,
            output_chars_post_cap=len(text),
        )
        self._verb(verb=verb, status="ok", latency_ms=latency)
        if is_mutation and not journaled:
            # M5 conjunction (success path): no ledger line = incident.
            self._trip(run_id, "journal_missing")
            return _CallAnswer(ok=False, abort=("kill_switch", "journal_missing"))
        self.stats.calls_bridged += 1
        ctx.executed.append({"verb": verb, "ok": True, "cached": False})
        if cacheable:
            self.cache.store(key, text, run_id=run_id, mutation=is_mutation)
        return _CallAnswer(ok=True, text=text)

    def _on_late_completion(
        self,
        task: asyncio.Future[Any],
        *,
        run_id: str,
        verb: str,
        is_mutation: bool,
        t0: float,
    ) -> None:
        """A dispatch thread that outlived its budget landed (or failed).

        Runs on the event loop thread (done callback). The result is
        NOT served (the run already aborted); a mutation that landed
        late gets its ledger row — the ledger stays the truth of what
        executed (the A-4 partiality rule; the wave-2 journaling of
        the thread-kill limitation).
        """
        try:
            try:
                task.result()
            except Exception:
                return  # the late tool failed — nothing landed
            if is_mutation:
                self.stats.late_mutations += 1
                self._event(kind="tool_call", run_id=run_id, verb=verb, meta={"late": True})
                _LOGGER.warning(
                    "codemode: LATE mutation completion run_id=%s verb=%s "
                    "(the effect landed after its run aborted)",
                    run_id,
                    verb,
                )
        except Exception:  # never break the loop from a callback
            _LOGGER.debug("codemode: late-completion journal failed", exc_info=True)

    # ── the batch envelope (the «1-3 messages» server half) ───────────────

    async def run_batch(
        self,
        operations: list[dict[str, Any]],
        *,
        wall_time_sec: float | None = None,
    ) -> BatchOutcome:
        """Execute a PACKAGE of operations through the enforcement path.

        THE HARNESS-SEAM CONTRACT (documented here for the harness
        spec; the harness zone is not edited by this wave — the format
        rides the store coordination):

        * input: ``[{verb: str, args: object}, …]`` — each op goes
          through the SAME path as a sandbox call (allowlist, arg
          drops, caps, scan, idempotency cache, M5 mutation journal);
        * output: ``{status, reason, run_id, detail, summary, results}``;
          ``summary = {total, ok, failed, cached}``; ``results[i] =
          {verb, ok, value|error, cached}``;
        * per-op TOOL failures do NOT abort the batch (data, the same
          as sandbox tool errors); SECURITY/CAP violations abort it —
          the error envelope carries the results-so-far (partiality
          inline), the ledger carries every op that executed;
        * no sandbox child is spawned: the batch is the host-side
          collapse of N direct calls into ONE round trip (the
          «1-3 messages» escalation seam with the harness).
        """
        run_id = uuid.uuid4().hex
        wall = min(
            wall_time_sec if wall_time_sec is not None else self.caps.wall_time_sec,
            self.caps.wall_time_sec,
        )
        deadline = time.monotonic() + wall
        started = time.monotonic()
        self.stats.runs += 1
        self._maybe_sweep()

        async def _no_stop() -> None:
            return None

        def _finish(envelope: CodeRunResult, results: list[BatchOpResult]) -> BatchOutcome:
            if envelope.status != "ok":
                self.stats.runs_failed += 1
                # EVERY batch abort path funnels through here — the
                # symmetric twin of run()'s finally-path: a not-ok
                # batch's MUTATION cache entries are untrusted (the
                # dispatch thread may land the write after the abort)
                # and must never be served. Preflight/shape refusals
                # have no entries yet — the call is a no-op there.
                if self.cache is None:
                    raise BridgeStateError("idempotency cache missing — bridge mis-wired")
                self.cache.invalidate_run(run_id, mutations_only=True)
            self._event(
                kind="run",
                run_id=run_id,
                latency_ms=(time.monotonic() - started) * 1000,
                output_chars_post_cap=0,
            )
            summary = {
                "total": len(results),
                "ok": sum(1 for r in results if r.ok),
                "failed": sum(1 for r in results if not r.ok),
                "cached": sum(1 for r in results if r.cached),
            }
            return BatchOutcome(envelope=envelope, results=results, summary=summary)

        refusal = self._preflight_refusal(run_id)
        if refusal is not None:
            return _finish(refusal.envelope, [])
        if not isinstance(operations, list):
            return _finish(error_run(run_id, "protocol_error", "batch_not_list"), [])
        for op in operations:
            if (
                not isinstance(op, dict)
                or not isinstance(op.get("verb"), str)
                or not isinstance(op.get("args"), dict)
            ):
                return _finish(error_run(run_id, "protocol_error", "batch_op_shape"), [])
        if len(operations) > self.caps.max_batch_ops:
            self._record_cap(run_id)
            return _finish(error_run(run_id, "cap_violation", "batch_ops"), [])

        ctx = _RunCtx(run_id=run_id, deadline=deadline, is_batch=True)
        results: list[BatchOpResult] = []
        total_chars = 0
        for op in operations:
            if ctx.deadline - time.monotonic() <= 0:
                self._record_cap(run_id)
                return _finish(error_run(run_id, "cap_violation", "wall_time"), results)
            answer = await self._bridge_call(ctx, op["verb"], op["args"], stop=_no_stop)
            if answer.abort is not None:
                reason, detail = answer.abort
                return _finish(error_run(run_id, reason, detail), results)
            self.stats.batch_ops_executed += 1
            if answer.ok:
                results.append(
                    BatchOpResult(
                        verb=op["verb"],
                        ok=True,
                        value=self._parse_like_child(answer.text),
                        cached=answer.cached,
                    )
                )
                total_chars += len(answer.text)
            else:
                results.append(BatchOpResult(verb=op["verb"], ok=False, error=answer.error_slug))
            if total_chars > self.caps.max_output_chars:
                self._record_cap(run_id)
                return _finish(error_run(run_id, "cap_violation", "batch_output_cap"), results)
        return _finish(ok_run(run_id), results)

    # ── outgoing inspection (scan + cap) ──────────────────────────────────

    def _inspect_outgoing(self, run_id: str, text: str, verb: str | None) -> tuple[str, str] | None:
        """Caps + fail-closed scan on text leaving the sandbox path.

        Returns ``(envelope_reason, detail)`` when the run must abort
        (journal rows already recorded), ``None`` when clean.
        """
        if len(text) > self.caps.max_output_chars:
            self._record_cap(run_id, verb, output_chars_post_cap=len(text))
            return "cap_violation", "output_cap"
        if self.scanner is None:
            raise BridgeStateError("secret scanner missing — bridge mis-wired")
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
        if not isinstance(process, asyncio.subprocess.Process):
            raise BridgeStateError("SandboxProcess built without a real subprocess handle")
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
            self._trip(run_id, "native_crash")
            _LOGGER.error(
                "codemode: native_crash run_id=%s rc=%s — kill switch tripped", run_id, rc
            )
        elif klass != "clean":
            self._event(kind="run_reaped", run_id=run_id)

    # ── the orphan janitor (A-4 reaping) ──────────────────────────────────

    def reap_orphaned_runs(self, *, max_age_sec: float = 3600.0) -> int:
        """Collect orphaned run state; journal ``run_reaped`` per victim.

        Two classes:

        * **live over-age children** — a tracked run whose process is
          still alive FAR beyond its wall cap (a scheduling accident):
          kill the tree, clean the scratch, journal;
        * **leaked scratch trees** — a bridge/host process died
          mid-run; the scratch tree survived. The tree's ``run_id``
          file attributes it; a tree older than ``max_age_sec`` cannot
          belong to a live run (the wall cap is seconds, not hours) —
          collect it and journal its run_id.

        Returns the number of collected orphans. Never raises into the
        caller paths (callers wrap it; direct callers get honest
        errors).
        """
        import shutil as _shutil

        collected = 0
        # (1) live over-age children
        now = time.monotonic()
        for run_id, sandbox in list(self._live_runs.items()):
            age = now - sandbox.wall_started
            if age > max(2.0 * self.caps.wall_time_sec, max_age_sec):
                _LOGGER.error(
                    "codemode: janitor reaping OVER-AGE live run run_id=%s age=%.0fs",
                    run_id,
                    age,
                )
                self._live_runs.pop(run_id, None)
                self._event(kind="run_reaped", run_id=run_id, meta={"age_sec": int(age)})
                collected += 1

                async def _kill(sb: SandboxProcess = sandbox) -> None:
                    await kill_tree(sb)
                    cleanup_scratch(sb)

                try:
                    asyncio.get_running_loop().create_task(_kill())
                except RuntimeError:
                    # no loop in this thread — the scratch at least dies
                    _shutil.rmtree(sandbox.scratch, ignore_errors=True)
        # (2) leaked scratch trees
        base = self.scratch_base
        if base is not None and base.is_dir():
            for tree in base.glob("vesma-codemode-*"):
                if not tree.is_dir():
                    continue
                try:
                    age_sec = time.time() - tree.stat().st_mtime
                except OSError:
                    continue
                if age_sec <= max_age_sec:
                    continue
                import contextlib as _contextlib

                run_id = ""
                with _contextlib.suppress(OSError):
                    run_id = (tree / "run_id").read_text(encoding="utf-8").strip()
                _shutil.rmtree(tree, ignore_errors=True)
                self._event(
                    kind="run_reaped", run_id=run_id or None, meta={"age_sec": int(age_sec)}
                )
                collected += 1
        return collected


__all__ = [
    "BatchOpResult",
    "BatchOutcome",
    "BridgeCaps",
    "BridgeStats",
    "CodeModeBridge",
    "IdempotencyCache",
    "KillSwitch",
    "RunOutcome",
    "StageGuard",
    "cache_key",
    "mutation_cacheable",
]
