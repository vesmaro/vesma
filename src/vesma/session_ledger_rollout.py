"""VESMA-R14.3 — rollout watch-and-copy ingester (the compact bridge, 2a-lite).

The harness's model-io rollout files
(``<zcode-home>/cli/rollout/model-io-sess_*.jsonl``) are the only
pre-compaction record of a session's window — but they DO NOT SURVIVE
until the ledger could need them: the harness keeps an LRU rotation
(cap ≈ 3 live files), ``rm -rf`` sweeps and config-wave recreations all
destroy them long before a later compaction could recover from them
(the writer-probe verdicts 854cb469 + f85ccb54/a2c3e734). The bridge is
therefore WATCH-AND-COPY: a bounded component in the catch-up processor
loop tails those files, reads byte DELTAS and flushes them into the
Session Context Ledger through the ONE flush surface
(:func:`vesma.session_ledger.ledger_flush`) — rate limits, at-rest
redaction, content-hash dedup and the byte-verify receipt are all
REUSED, no second write path exists (archcom contract §2: one writer,
SecE strip class).

Tolerance contract (the file's own lifecycle is hostile, the ingester
must be boring about it):

* file DISAPPEARED (LRU rotation / ``rm -rf``) — the state is dropped
  QUIETLY (a counter, one debug line; the ingested content already
  lives in the ledger);
* file RECREATED under the same name — the state is RESET: the next
  drain reads the new file from byte 0; the ledger's content-hash dedup
  absorbs everything that re-arrives unchanged, so a reset is
  idempotent and free of quota. The detector does NOT rely on inode
  semantics alone: overlayfs (containers — CI runners and the product
  deployment target) may REUSE the inode number of an unlinked file
  for its same-name replacement, so the reset fires on ANY of a
  different ``st_ino``, a size regression below the tracked offset, or
  a HEAD-FINGERPRINT mismatch (the first ``min(size, 4096)`` bytes no
  longer extend the tracked head prefix — the reused-inode case);
* file TRUNCATED in place (same inode, smaller size) — same reset path;
* a line longer than the per-cycle byte budget is consumed in budget
  slices (each slice's chunks flush as their own items — the slices
  partition the line, byte coverage holds; the dedup keeps re-read
  slices stable);
* a PARTIAL trailing line (no newline yet) is left unread until the
  writer finishes it — offsets only advance over complete lines, so a
  byte is never ingested twice or skipped.

First sight of a file starts at its CURRENT size (forward-only — a
first enable must not flood the ledger with days-old backlog; the
SessionStart-ingest hook and the flush API cover the identity and the
explicit material instead). The per-file state
(``inode`` + ``offset`` + head fingerprint) is PERSISTED in the meta
table (the config-free plane — the awareness-cursor pattern) keyed by a
hash of the absolute path, so a service restart resumes instead of
re-reading (and re-delivery after a state loss is absorbed by the dedup
anyway).

Identity: the ledger rows need ``(project, agent, session)``; the
rollout FILENAME supplies only the session half (everything between
``model-io-`` and ``.jsonl``), so ``project`` and ``agent`` are config
keys (:class:`vesma.config.SessionLedgerConfig`). Fail-closed: any
missing or malformed input (enabled flag, path, project, agent) leaves
the component OFF; an undecodable filename is skipped with a counter.

Budget: ``rollout_max_bytes_per_cycle`` bounds the delta bytes read per
drain (the R14.2 ``vector_chunk_budget_per_cycle`` pattern); the flush
batches are bounded by the ledger's own ``max_items_per_flush`` AND by
the write limiter's CURRENT headroom (``ledger_flush_headroom``,
PARTIAL-SAFE — the default-deadlock fix, map
ae7564d5: a full group built at a cap ABOVE the limiter refused WHOLE
forever because ``recent + incoming > limit`` already holds at
``recent=0``, stalling the offset in an unrecoverable RATE LIMITED
loop). A cycle therefore accepts what fits and leaves the remainder in
the file for the next cycle — a full group can never deadlock the
drain regardless of the numeric defaults; the tracked-file count is
bounded by ``rollout_max_files`` (most recently modified wins, name
tie-break — deterministic).

Observability: the drain returns COUNTERS ONLY (no content — the same
audit discipline as the flush); the processor loop records the drain
under the ``ingest.rollout`` verb vitals and
``stats()["session_ledger"]["rollout"]`` carries the counters.
Honesty of the counters: they are PROCESS-LOCAL (a restart zeroes
them — durability lives in the persisted offsets, not here), and the
stall accounting splits in two classes: a PREDICTED per-session quota
stall (the headroom snapshot predicted no room BEFORE a flush was
attempted) increments ``stalls_total`` WITHOUT
``flush_failures_total`` (no flush was attempted — the refusal was
foreseen, not observed) and ends only THAT file's drain — the next
tracked file is its own session with its own headroom snapshot, so a
hot producer (a session writing faster than its limiter window
recharges) cannot starve its siblings, and several files may stall
within one cycle. A refusal actually raised by the flush (a racing
writer consumed the window: REST flushes share the bucket) increments
BOTH counters and ends the whole cycle. In every stop shape the offset
is left at the last successful group boundary — the unconsumed bytes
are re-read next cycle (pull-based, nothing is lost, only late).

Still out of scope: the upstream PreCompact wiring (track 2b — waits
for the vendor channel, owner's word), compact-summary production (the
R9.0/R9.1 compact flow), retrieval (the session-lane already reads the
ledger — no new surface, contract §2).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

from vesma.session_ledger import ledger_chunks, ledger_flush_headroom

if TYPE_CHECKING:
    from vesma.manager import MemoryManager

logger = logging.getLogger(__name__)

#: The tracked rollout file pattern (the harness's model-io writer).
#: The session id is everything between the ``model-io-`` prefix and the
#: ``.jsonl`` suffix — including the subagent spelling
#: (``model-io-sess_subagent_agent_<uuid>.jsonl``).
ROLLOUT_FILE_GLOB: Final[str] = "model-io-sess_*.jsonl"
ROLLOUT_FILE_RE: Final[re.Pattern[str]] = re.compile(r"^model-io-(?P<session>.+)\.jsonl$")

#: Session id shape — the same hygiene rule the ledger flush enforces
#: (bounded printable-ASCII token); pre-checked here so a hostile
#: filename never reaches the flush boundary.
_SESSION_SHAPE_RE: Final[re.Pattern[str]] = re.compile(r"[\x21-\x7E]{1,128}")

#: The ledger agent alphabet — pre-checked so a misconfigured agent slug
#: can never mint a ledger row (the flush boundary would refuse it every
#: cycle; fail-closed means refuse once, at the config plane).
_AGENT_SHAPE_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9_-]{1,64}")

#: Meta-table key prefix for the persisted per-file state (the
#: config-free plane — the awareness-cursor pattern). The suffix is
#: ``sha256(abs_path)[:16]``; the VALUE carries the absolute path for
#: operator diagnostics, so a key is never ambiguous.
ROLLOUT_STATE_PREFIX: Final[str] = "led:rollout:"

#: Head-fingerprint window (bytes) for the recreation detector. The
#: inode identity is NOT a reliable recreation signal on all
#: filesystems — overlayfs (containers: CI runners AND the product
#: deployment target) may REUSE the inode number of an unlinked file
#: for the recreated one, so a (st_dev, st_ino) pair alone misses the
#: same-name recreation. The head fingerprint closes that gap: a
#: recreated file whose first bytes differ from the tracked head is a
#: reset even when the inode number survived the round trip. 4 KiB is
#: far below the byte budget and covers the first rollout records.
ROLLOUT_HEAD_BYTES: Final[int] = 4096


def _head_fingerprint(head: bytes) -> str:
    """The head fingerprint (sha256[:16]) — the recreation detector's key."""
    return hashlib.sha256(head).hexdigest()[:16]


@dataclass
class _RolloutFileState:
    """Per-file watch state: the inode the offset belongs to + the offset."""

    inode: int
    offset: int
    #: Fingerprint (sha256[:16]) of the file's first ``head_len`` bytes —
    #: the recreation detector that does not depend on inode semantics.
    head_fp: str = ""
    #: How many head bytes the fingerprint covers (monotonically grows
    #: to :data:`ROLLOUT_HEAD_BYTES` as the file grows).
    head_len: int = 0


@dataclass
class _FlushGroup:
    """One ``ledger_flush`` batch: its diff items + the SOURCE byte span.

    ``src_bytes`` is the exact span of the watched file this group was
    built from (whole lines, or a proportional share of a giant line
    split across groups — the shares always sum to the line's length),
    so the offset advances EXACTLY over flushed bytes and never re-reads
    a flushed byte range.
    """

    items: list[str] = field(default_factory=list)
    src_bytes: int = 0


class RolloutWatchIngester:
    """Tail the harness rollout files and flush byte deltas into the ledger.

    ONE instance per manager (lazily created by
    ``MemoryManager.drain_rollout_ingest``); the processor loop is the
    only drain caller, so the in-memory state is single-thread. The
    class is deliberately FILE-PLUMBING ONLY: every write goes through
    ``mgr.ledger_flush`` and every chunk through
    :func:`vesma.session_ledger.ledger_chunks` (the R14.2 token gate) —
    this module adds no redaction, no quota logic and no SQL. Never
    raises: every failure mode is a counter + a log line (the
    processor-loop vitals boundary records the drain as a verb).
    """

    def __init__(
        self,
        *,
        watch_dir: str,
        project: str,
        agent: str,
        max_bytes_per_cycle: int,
        max_files: int,
    ) -> None:
        self._watch_dir = watch_dir
        self._project = project
        self._agent = agent
        self._max_bytes_per_cycle = max_bytes_per_cycle
        self._max_files = max_files
        self._states: dict[Path, _RolloutFileState] = {}
        self._config_error_logged = False
        #: Process-local counters (health surface; counters only).
        self.counters: dict[str, int] = {
            "files_tracked": 0,
            "files_dropped_total": 0,
            "files_reset_total": 0,
            "files_skipped_name_total": 0,
            "oversize_slices_total": 0,
            "flushes_total": 0,
            "flush_failures_total": 0,
            "items_flushed_total": 0,
            "bytes_ingested_total": 0,
            "stalls_total": 0,
        }

    # ── state plane ───────────────────────────────────────────────────────

    @staticmethod
    def _state_key(path: Path) -> str:
        return ROLLOUT_STATE_PREFIX + hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]

    def _load_state(self, mgr: MemoryManager, path: Path) -> _RolloutFileState | None:
        """Resume a persisted state (survives service restarts).

        A corrupt/unreadable state is a RESET, never a crash: the
        content-hash dedup absorbs the re-delivery. Legacy rows (written
        before the head-fingerprint fields existed) resume with an empty
        head — the fingerprint extends on the first cycle.
        """
        raw = mgr.sqlite.get_meta(self._state_key(path))
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            inode = int(data["inode"])
            offset = int(data["offset"])
            if offset < 0 or inode <= 0:
                raise ValueError("negative offset or non-positive inode")
            head_fp = str(data.get("head_fp", ""))
            head_len = int(data.get("head_len", 0))
            if head_len < 0 or head_len > ROLLOUT_HEAD_BYTES:
                raise ValueError("head_len out of range")
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            logger.warning(
                "rollout_ingest: corrupt persisted state for %s (%s) — resetting",
                path.name,
                exc,
            )
            return None
        return _RolloutFileState(inode=inode, offset=offset, head_fp=head_fp, head_len=head_len)

    def _save_state(self, mgr: MemoryManager, path: Path, state: _RolloutFileState) -> None:
        mgr.sqlite.set_meta(
            self._state_key(path),
            json.dumps(
                {
                    "path": str(path),
                    "inode": state.inode,
                    "offset": state.offset,
                    "head_fp": state.head_fp,
                    "head_len": state.head_len,
                }
            ),
        )

    def _drop_state(self, mgr: MemoryManager, path: Path) -> None:
        self._states.pop(path, None)
        try:
            mgr.sqlite.delete_meta(self._state_key(path))
        except Exception as exc:  # pragma: no cover — meta plane is robust
            logger.warning("rollout_ingest: state delete failed for %s (%s)", path.name, exc)

    # ── discovery ────────────────────────────────────────────────────────

    def _tracked_paths(self) -> list[Path]:
        """The most recently modified rollout files, bounded by the cap.

        Newest first so live sessions always fit under the cap; the
        name is the deterministic tie-break. Every file is stat'ed
        ONCE (per-file try) — a file vanishing mid-scan just misses the
        cycle. Directory errors (missing dir, permission) return an
        empty list — the component stays silent about an absent tree.
        """
        try:
            candidates = sorted(
                self._watch_dir_glob(),
                key=lambda p: (p.stat().st_mtime_ns, p.name),
                reverse=True,
            )
        except OSError:
            return []
        return candidates[: self._max_files]

    def _watch_dir_glob(self) -> list[Path]:
        """Glob + stat guard for the tracked pattern (the OSError boundary)."""
        watch_dir = Path(self._watch_dir)
        out: list[Path] = []
        for p in watch_dir.glob(ROLLOUT_FILE_GLOB):
            try:
                if p.is_file():
                    out.append(p)
            except OSError:
                continue
        return out

    # ── the drain ────────────────────────────────────────────────────────

    def drain(self, mgr: MemoryManager) -> dict[str, int]:
        """One bounded pass over the tracked rollout files (counters only).

        Reads at most ``max_bytes_per_cycle`` delta bytes TOTAL across
        all files this cycle, flushes complete-line content as ``diff``
        batches through ``mgr.ledger_flush`` and persists the per-file
        offsets. Groups are capped to the limiter's current headroom
        (partial-safe — a full group never deadlocks the drain, map
        ae7564d5). A PREDICTED per-session quota stall (no flush was
        attempted) ends only that file's drain — the next tracked file
        is a different session with its own headroom snapshot, so the
        cycle continues. A flush refusal/error actually RAISED by the
        flush (the plane refusing) ends the cycle; in both cases the
        offsets sit at the last successful group — the unconsumed bytes
        are re-read next cycle.
        """
        result: dict[str, int] = {
            "scanned_files": 0,
            "files_ingested": 0,
            "items_flushed": 0,
            "bytes_ingested": 0,
            "flushes": 0,
            "stalled": 0,
        }
        if not _AGENT_SHAPE_RE.fullmatch(self._agent or ""):
            # Fail-closed config: an invalid agent slug can never mint a
            # valid ledger row — refuse the whole drain, loudly, ONCE.
            if not self._config_error_logged:
                self._config_error_logged = True
                logger.error(
                    "rollout_ingest: rollout_agent %r does not match the ledger agent "
                    "alphabet [a-z0-9_-]{1,64} — drain refused (fix the config)",
                    self._agent,
                )
            return result

        budget_left = self._max_bytes_per_cycle
        tracked = self._tracked_paths()
        for path in tracked:
            if budget_left <= 0:
                break
            result["scanned_files"] += 1
            consumed = self._drain_file(mgr, path, budget_left)
            if consumed is None:
                continue  # dropped/reset/skip — nothing ingested this cycle
            # Accumulate FIRST, stall after: a partial-safe cycle can
            # accept whole groups before the stop (the default-deadlock
            # fix shape) — dropping the already-done work from the
            # result on the stall exit would be a counter lie (the
            # offset moved, the rows are in the ledger; pre-fix a
            # stalled cycle always consumed zero, so none was lost).
            result["bytes_ingested"] += consumed["bytes_ingested"]
            self.counters["bytes_ingested_total"] += consumed["bytes_ingested"]
            result["items_flushed"] += consumed["items_flushed"]
            result["flushes"] += consumed["flushes"]
            if consumed["flushes"]:
                result["files_ingested"] += 1
            # The budget is spent by whatever was ingested — including a
            # file that went on to stall (the ingested bytes are real);
            # with a predicted-stall continue this MUST happen before the
            # stall check or the cycle would exceed the byte budget.
            budget_left -= consumed["bytes_ingested"]
            if consumed["stalled"]:
                result["stalled"] += 1
                self.counters["stalls_total"] += 1
                if consumed["stall_predicted"]:
                    # A PREDICTED per-session quota stall: only THIS
                    # session's window is spent. Siblings own their own
                    # sessions (each per-file drain re-snapshots its own
                    # headroom), so a hot producer must not starve them —
                    # keep draining the next file.
                    continue
                # A real flush refusal/error/backpressure: the plane is
                # refusing — end the cycle, retry next cycle.
                break
        # Reconcile: a state-tracked file that vanished BETWEEN cycles
        # (LRU rotation / rm -rf) is not in this scan — drop its state
        # quietly. A file merely beyond the cap still stats fine and
        # keeps its state (it is simply not drained this cycle).
        scanned = set(tracked)
        for path in list(self._states):
            if path in scanned:
                continue
            try:
                path.stat()
            except (FileNotFoundError, OSError):
                logger.debug(
                    "rollout_ingest: file vanished between cycles — dropping state: %s",
                    path.name,
                )
                self.counters["files_dropped_total"] += 1
                self._drop_state(mgr, path)
        self.counters["files_tracked"] = len(self._states)
        return result

    # ── one file ─────────────────────────────────────────────────────────

    def _drain_file(
        self, mgr: MemoryManager, path: Path, budget_left: int
    ) -> dict[str, int] | None:
        """Drain one file within ``budget_left`` delta bytes.

        Returns the consumed counters, or ``None`` when the file was
        dropped/reset/skipped (nothing to ingest this cycle). The
        ``stalled`` flag marks a quota/ceiling/error stop; the
        ``stall_predicted`` sub-flag splits the classes for the caller:
        a PREDICTED per-session stall (the headroom snapshot showed no
        room BEFORE any flush was attempted) is only THIS session's
        window being spent — the caller CONTINUES with the next tracked
        file (each file's drain re-snapshots its own session's headroom,
        so a hot producer cannot starve its siblings), while a real
        flush refusal/error (``stall_predicted`` = 0) ends the whole
        drain. A FAILED headroom snapshot itself (transient DB error)
        takes the predicted shape too — a conservative per-file stall
        that keeps the ``Never raises`` contract.
        """
        counters: dict[str, int] = {
            "bytes_ingested": 0,
            "items_flushed": 0,
            "flushes": 0,
            "stalled": 0,
            # 1 = the PREDICTED quota stall (no flush attempted) — the
            # caller may continue with the next tracked file; a real
            # flush refusal/error leaves it 0 and ends the whole drain.
            "stall_predicted": 0,
        }
        session = self._session_of(path)
        if session is None:
            self.counters["files_skipped_name_total"] += 1
            return None
        try:
            st = path.stat()
        except FileNotFoundError:
            # LRU rotation / rm -rf: drop the state QUIETLY (the content
            # already lives in the ledger).
            if path in self._states:
                logger.debug("rollout_ingest: file vanished — dropping state: %s", path.name)
                self.counters["files_dropped_total"] += 1
            self._drop_state(mgr, path)
            return None
        except OSError as exc:
            logger.warning("rollout_ingest: stat failed for %s (%s) — skipping", path.name, exc)
            return None

        state = self._resolve_state(mgr, path, st)
        delta = st.st_size - state.offset
        if delta <= 0:
            return counters
        window = min(delta, budget_left)
        try:
            with path.open("rb") as fh:
                fh.seek(state.offset)
                raw_window = fh.read(window)
        except (FileNotFoundError, OSError) as exc:
            # Vanished mid-drain: the next cycle's stat path handles the
            # drop; this cycle contributes nothing.
            logger.warning("rollout_ingest: read failed for %s (%s) — skipping", path.name, exc)
            return None

        # ── complete lines only; the oversize policy consumes a ──────────
        # ── newline-less FULL window in slices (a single line longer   ──
        # ── than the budget must not wedge the offset forever).       ──
        newline_pos = raw_window.rfind(b"\n")
        full_budget_read = len(raw_window) == window and window < delta
        if newline_pos < 0:
            if not full_budget_read:
                return counters  # a partial trailing line — wait for the writer
            consumed_bytes = len(raw_window)
            lines_raw = [raw_window]
            self.counters["oversize_slices_total"] += 1
            logger.info(
                "rollout_ingest: oversize line (> %d budget bytes) consumed in slices: %s",
                self._max_bytes_per_cycle,
                path.name,
            )
        else:
            consumed_bytes = newline_pos + 1
            lines_raw = raw_window[:consumed_bytes].splitlines(keepends=True)
            # bytes.splitlines breaks on \r and \r\n too; the byte
            # spans still PARTITION the consumed region, so the exact
            # accounting below holds for any line-ending convention.
            if not lines_raw:  # pragma: no cover — rfind >= 0 implies content
                lines_raw = [raw_window[:consumed_bytes]]

        flush_cap = mgr.settings.session_ledger.max_items_per_flush
        # ── PARTIAL-SAFE grouping (the default-deadlock fix, map ──────
        # ── ae7564d5): the flush surface refuses an over-quota batch  ──
        # ── WHOLE (batch-atomic by contract §2.2), so a group built   ──
        # ── at ``max_items_per_flush`` ABOVE the per-session limiter  ──
        # ── could never pass even with ``recent=0`` (64 > 60 at the   ──
        # ── shipped defaults): every cycle RATE LIMITED, offset frozen. ──
        # Snapshot the class headroom and cap the groups to it: each   ──
        # cycle accepts what fits, the remainder stays in the file for ──
        # the next cycle (pull-based re-read — nothing is lost). The   ──
        # local ``quota_left`` model tracks this cycle's own accepted  ──
        # rows (dedup'd re-deliveries consume nothing); a racing       ──
        # writer can still make a flush refuse — the existing stall    ──
        # path below covers that case.                                  ──
        try:
            headroom = ledger_flush_headroom(mgr, self._project, session)
        except Exception as exc:
            # The headroom snapshot is a DB READ — a transient DB error
            # must NOT escape the drain (the manager's ``Never raises``
            # contract): degrade to a CONSERVATIVE stall for this file
            # (predicted shape → the caller continues with the siblings;
            # the next cycle re-reads the same bytes, nothing is lost).
            logger.warning(
                "rollout_ingest: headroom snapshot failed (%s) — conservative "
                "stall for this file, retry next cycle: %s session=%s",
                type(exc).__name__,
                path.name,
                session,
            )
            counters["stalled"] = 1
            counters["stall_predicted"] = 1
            return counters
        build_cap = flush_cap if headroom < 0 else max(1, min(flush_cap, headroom))
        quota_left = -1 if headroom < 0 else headroom
        # Blank-line-only content arrives as an items-less group — the
        # loop below consumes its bytes without flushing (a blank-line
        # tail must never wedge the offset).
        groups = self._build_groups(lines_raw, build_cap)
        for group in groups:
            if not group.items:
                # A trailing items-less group (only blank-line bytes):
                # consume its bytes — nothing to flush, nothing to wait for.
                state.offset += group.src_bytes
                self._save_state(mgr, path, state)
                counters["bytes_ingested"] += group.src_bytes
                continue
            if 0 <= quota_left < len(group.items):
                # The window's room is spent (this cycle's own flushes
                # took it; a racing REST writer can take it too). Stop
                # BEFORE attempting a flush the snapshot predicts will
                # refuse: the offset sits at the last accepted group,
                # the remaining bytes are re-read next cycle. Counters
                # honesty: this is a STALL, not a flush FAILURE —
                # nothing was attempted. Honesty caveat on the
                # predicate: it counts every group item as NEW, so an
                # all-dedup group (re-read after a state reset) stalls
                # until the window slides even though the real flush
                # would pass quota-free (it skips the limiter at
                # pending=0) — self-healing on the next window, not a
                # defect. ``stall_predicted`` tells the caller this is a
                # PER-SESSION window limit (each file's drain re-snapshots
                # its own session's headroom), so the cycle may continue
                # with the siblings instead of ending.
                counters["stalled"] = 1
                counters["stall_predicted"] = 1
                logger.warning(
                    "rollout_ingest: quota headroom exhausted (%d left < %d items) "
                    "— this file's drain stalls for the cycle; offset kept at %d: "
                    "%s session=%s",
                    quota_left,
                    len(group.items),
                    state.offset,
                    path.name,
                    session,
                )
                return counters
            try:
                receipt = mgr.ledger_flush(
                    project=self._project,
                    agent=self._agent,
                    session=session,
                    diffs=group.items,
                )
            except Exception as exc:
                from vesma.session_ledger import (
                    LedgerBackpressureError,
                    LedgerDisabledError,
                    LedgerRateLimitError,
                )

                # ``stall_predicted`` stays 0 — a real refusal/error means
                # the PLANE refused: the caller ends the whole drain.
                self.counters["flush_failures_total"] += 1
                counters["stalled"] = 1
                if isinstance(exc, (LedgerRateLimitError, LedgerBackpressureError)):
                    logger.warning(
                        "rollout_ingest: ledger backpressure (%s) — drain stalls for this "
                        "cycle; offset kept at %d: %s session=%s",
                        type(exc).__name__,
                        state.offset,
                        path.name,
                        session,
                    )
                elif isinstance(exc, LedgerDisabledError):
                    logger.warning(
                        "rollout_ingest: ledger disabled — drain stops (session=%s)", session
                    )
                else:
                    logger.error(
                        "rollout_ingest: flush failed (%s) — offset kept at %d, retry next "
                        "cycle: %s session=%s",
                        type(exc).__name__,
                        state.offset,
                        path.name,
                        session,
                    )
                return counters
            # Success: advance the offset over EXACTLY this group's
            # source span and persist (restart-safe).
            state.offset += group.src_bytes
            self._save_state(mgr, path, state)
            counters["flushes"] += 1
            counters["items_flushed"] += int(receipt.get("stored", 0)) + int(
                receipt.get("deduplicated", 0)
            )
            counters["bytes_ingested"] += group.src_bytes
            self.counters["flushes_total"] += 1
            self.counters["items_flushed_total"] += int(receipt.get("stored", 0)) + int(
                receipt.get("deduplicated", 0)
            )
            # Quota model: only NEW rows consume the bucket (dedup'd
            # re-deliveries write nothing and cost nothing — the same
            # accounting the flush's own check makes).
            if quota_left >= 0:
                quota_left -= int(receipt.get("stored", 0))
        return counters

    def _resolve_state(
        self, mgr: MemoryManager, path: Path, st: os.stat_result
    ) -> _RolloutFileState:
        """The live state for ``path``: memory → persisted → fresh.

        Recreation detection does NOT rely on inode semantics alone
        (overlayfs — containers and the product deployment target — MAY
        reuse the inode number of an unlinked file for its same-name
        replacement). The detector fires a RESET on ANY of:

        * a different ``st_ino`` (the strong signal where the FS honors
          it);
        * a size regression below the tracked offset (in-place
          truncation / shorter rewrite);
        * a HEAD-FINGERPRINT mismatch: the first ``min(size, 4096)``
          bytes no longer extend the tracked head prefix — a same-name
          recreation with different content is a reset even when the
          inode number survived (the overlayfs case).

        A reset re-reads from byte 0; the ledger's content-hash dedup
        makes the re-delivery idempotent and quota-free. On a match the
        tracked head extends monotonically toward
        :data:`ROLLOUT_HEAD_BYTES`. Fresh first sight starts at the
        CURRENT size (forward-only).
        """
        head = self._read_head(path, st.st_size)
        state = self._states.get(path)
        if state is None:
            persisted = self._load_state(mgr, path)
            if persisted is not None and persisted.inode == st.st_ino:
                state = persisted
            elif persisted is not None:
                logger.info(
                    "rollout_ingest: file recreated under the same name (inode %s → %s) "
                    "— resetting state: %s",
                    persisted.inode,
                    st.st_ino,
                    path.name,
                )
                self.counters["files_reset_total"] += 1
                return self._fresh_state(mgr, path, st, head, reset=True)
            else:
                return self._fresh_state(mgr, path, st, head, reset=False)  # first sight
        reason: str | None = None
        if state.inode != st.st_ino:
            reason = f"inode {state.inode} → {st.st_ino}"
        elif st.st_size < state.offset:
            reason = f"size {st.st_size} < offset {state.offset}"
        elif head is not None and len(head) < state.head_len:
            # The file shrank below its own tracked head prefix — a
            # shorter rewrite; treat as recreation (conservative).
            reason = f"head shrank below tracked prefix ({len(head)} < {state.head_len})"
        elif (
            head is not None
            and state.head_len > 0
            and (_head_fingerprint(head[: state.head_len]) != state.head_fp)
        ):
            reason = (
                f"head fingerprint mismatch over the first {state.head_len} bytes "
                "(same-name recreation under a reused inode)"
            )
        if reason is not None:
            logger.info(
                "rollout_ingest: state reset (%s): %s",
                reason,
                path.name,
            )
            self.counters["files_reset_total"] += 1
            return self._fresh_state(mgr, path, st, head, reset=True)
        if head is not None and len(head) > state.head_len:
            # Monotone head extension (the file grew; track the longer
            # prefix — a later recreation must mismatch against the
            # LONGEST head seen, not the shortest).
            state.head_fp = _head_fingerprint(head)
            state.head_len = len(head)
        return state

    def _fresh_state(
        self, mgr: MemoryManager, path: Path, st: os.stat_result, head: bytes | None, *, reset: bool
    ) -> _RolloutFileState:
        """Register a fresh state (first sight or post-reset) and persist it.

        ``reset=True`` re-reads from byte 0 (the recreation must be
        re-ingested — the dedup absorbs the overlap); first sight starts
        at the CURRENT size (forward-only, no backlog flood).
        """
        state = _RolloutFileState(
            inode=st.st_ino,
            offset=0 if reset else st.st_size,
            head_fp=_head_fingerprint(head) if head is not None else "",
            head_len=len(head) if head is not None else 0,
        )
        self._states[path] = state
        self._save_state(mgr, path, state)
        return state

    @staticmethod
    def _read_head(path: Path, size: int) -> bytes | None:
        """The file's first ``min(size, ROLLOUT_HEAD_BYTES)`` bytes.

        ``None`` on an I/O error — the caller skips the fingerprint
        check for this cycle (the other detectors still apply).
        """
        window = min(size, ROLLOUT_HEAD_BYTES)
        if window <= 0:
            return b""
        try:
            with path.open("rb") as fh:
                return fh.read(window)
        except (FileNotFoundError, OSError):
            return None

    # ── chunking + grouping ──────────────────────────────────────────────

    @staticmethod
    def _build_groups(lines_raw: list[bytes], flush_cap: int) -> list[_FlushGroup]:
        """Group per-line chunks into flush batches with exact byte spans.

        Each complete line's text is token-gate chunked
        (:func:`vesma.session_ledger.ledger_chunks`); whole LINES are
        packed into a group until the ledger's per-flush item cap would
        overflow. A single line whose chunk count alone exceeds the cap
        is split across consecutive groups, its byte span divided
        proportionally by chunk counts (the LAST slice absorbs the
        integer remainder) — the shares sum to the line's exact length,
        so advancing offsets per group never skips or re-flushes bytes.
        """
        groups: list[_FlushGroup] = []
        current = _FlushGroup()
        for line_raw in lines_raw:
            line_bytes = len(line_raw)
            text = line_raw.decode("utf-8", errors="replace")
            chunks = [c.text for c in ledger_chunks(text)]
            if not chunks:
                # Whitespace-only line: its bytes ride with the CURRENT
                # group (flushed or not, the offset must consume them —
                # they carry no content and re-reading them forever
                # would wedge the drain on a blank-line tail).
                current.src_bytes += line_bytes
                continue
            if len(chunks) > flush_cap:
                # Close the current group, then split the giant line.
                if current.items or current.src_bytes:
                    groups.append(current)
                    current = _FlushGroup()
                total = len(chunks)
                consumed_share = 0
                for start in range(0, total, flush_cap):
                    slice_items = chunks[start : start + flush_cap]
                    is_last = start + flush_cap >= total
                    if is_last:
                        share = line_bytes - consumed_share
                    else:
                        share = line_bytes * len(slice_items) // total
                    consumed_share += share
                    groups.append(_FlushGroup(items=slice_items, src_bytes=share))
                continue
            if current.items and len(current.items) + len(chunks) > flush_cap:
                groups.append(current)
                current = _FlushGroup()
            current.items.extend(chunks)
            current.src_bytes += line_bytes
        if current.items or current.src_bytes:
            groups.append(current)
        return groups

    # ── helpers ──────────────────────────────────────────────────────────

    @staticmethod
    def _session_of(path: Path) -> str | None:
        """The ledger session id from the rollout filename, or ``None``."""
        match = ROLLOUT_FILE_RE.match(path.name)
        if match is None:
            return None
        session = match.group("session")
        if not _SESSION_SHAPE_RE.fullmatch(session):
            return None
        return session
