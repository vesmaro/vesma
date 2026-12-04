"""CodeMode wave 1 — the process layer: bwrap + throwaway Deno (§4.1/§A.2).

Owns the ratified layer-2 mechanics ONLY — launching, capping and
reaping the sandbox child. Everything semantic (allowlist, caps
accounting, scanning, journaling) lives in the bridge; everything wire
lives in the protocol module. Per-run isolation is structural: every
run gets a fresh scratch tree and a fresh process — heap state cannot
leak between runs by construction (§C-7).

Ratified mechanics implemented here (cascade review §A.2, probe §B):

* bwrap: userns + pid/ipc/uts/net namespaces (+ cgroup-try), tmpfs
  over the sensitive prefixes, ``--ro-bind / /`` with the runtime dir
  explicitly re-bound read-only on top of its mask, ``--die-with-parent``,
  ``--no-new-privs``;
* CONSTRUCTED environment: ``env -i`` — NOTHING is inherited from the
  kernel process; PATH is minimal, HOME/TMPDIR/DENO_DIR point into the
  throwaway scratch (zero secrets by construction, §C-4);
* permissions: NO permission flags + ``--no-prompt`` — the ratified
  deny canon (the ``--allow-none`` flag does NOT exist, probe §B-2);
* v8 heap cap: ``--v8-flags=--max-old-space-size=N`` (the process
  memory cap; the unit-level MemoryMax stays systemd's business);
* runtime pin: the binary's sha256 is verified BEFORE every launch;
  a mismatch raises :class:`SandboxUnavailableError` — the bridge turns
  that into the fail-closed fallback, never a kernel crash (§4.1);
* throwaway: the scratch tree is deleted when the process is reaped;
  the child process group is SIGKILLed on every stop path.

The deno binary is NOT part of the wheel/distribution — it is found
via config (path + sha256 pin) or the ``VESMA_CODEMODE_DENO_PATH``
contract (§4.1: binary outside the wheel, env contract documented).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from vesma.codemode_stubs import RUNNER_TS, STUBS_TS, stubs_version

#: The ratified runtime pin — deno 2.9.8, binary sha256 (cascade review
#: §B-2). The CONFIG value must equal this at the config boundary; this
#: constant is the build-side source of truth the tests pin against.
DENO_298_SHA256: Final[str] = "368bca08999e02c6911b8f248167b582276b1f547db5712b6e736d7eda1dbda7"

#: Host prefixes masked with tmpfs inside the sandbox (existing ones
#: only — a missing mountpoint would fail the whole bwrap launch).
#: /tmp is masked so the scratch bind (later) is the ONLY host-visible
#: tmp content; /home + /var/home mask the secrets-bearing home tree
#: (the probe §B-1 host layout); /var/tmp and /run/user complete it.
_MASK_CANDIDATES: Final[tuple[str, ...]] = (
    "/tmp",  # nosec B108 — bwrap tmpfs MASK candidate: the sandbox hides the host tmp inside its namespaces (deliberate design, §A.2), not a shared-dir usage
    "/var/tmp",  # nosec B108 — bwrap tmpfs MASK candidate: same masking rationale as /tmp above
    "/home",
    "/var/home",
    "/run/user",
)

#: The bwrap binary candidates (PATH order, first hit wins).
_BWRAP_CANDIDATES: Final[tuple[str, ...]] = ("/usr/bin/bwrap", "/bin/bwrap")


def mask_mount_points(candidates: Iterable[str]) -> list[str]:
    """Resolve mask candidates to bwrap ``--tmpfs`` mount points.

    Symlinked candidates mount at their REALPATH target: bubblewrap
    refuses to mount on a symlink destination ("Can't mount on symlink
    destination") — ostree layouts make ``/home`` a symlink to
    ``/var/home``, and the naive two-candidate mask list killed the
    child before the protocol handshake (2026-12-04 prod incident,
    ``child_eof`` on the host service). Deduping by realpath keeps
    every real target masked exactly once, so a symlinked ``/home``
    and its ``/var/home`` twin collapse into one tmpfs that hides both
    paths. Non-existent candidates are skipped (pre-existing behavior).
    """
    mounts: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not os.path.isdir(candidate):
            continue
        target = os.path.realpath(candidate)
        if target in seen:
            continue
        seen.add(target)
        mounts.append(target)
    return mounts


class SandboxUnavailableError(Exception):
    """The sandbox cannot start — the fail-closed fallback signal.

    ``slug`` is a short machine string (lands in the fallback envelope
    detail and the ``codemode_events`` row): ``runtime_missing``,
    ``runtime_pin_mismatch``, ``bwrap_missing``, ``sandbox_pipes_missing``.
    NEVER carries paths into user-visible surfaces beyond the slug.
    """

    def __init__(self, slug: str) -> None:
        super().__init__(slug)
        self.slug = slug


class SandboxStateError(RuntimeError):
    """An internal sandbox-lifecycle invariant is broken.

    Raised INSTEAD of a bare ``assert`` on the process-layer
    enforcement paths (the CI bandit B101 fix): asserts vanish under
    ``python -O``, an explicit raise fails closed and LOUD. Reaching
    one of these is a coding error (a mis-built
    :class:`SandboxProcess`), never an expected condition — the raise
    is deliberately the alarm, not a handled case.
    """


def file_sha256(path: Path) -> str:
    """Stream a file's sha256 (the runtime binary is ~100 MB)."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_bwrap() -> str | None:
    """Locate the bwrap binary (None → the caller fails closed)."""
    for candidate in _BWRAP_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


#: Pin-verification cache keyed by file identity — a replaced binary
#: changes (path, size, mtime_ns) and is re-verified. This keeps the
#: per-launch verification honest WITHOUT re-hashing ~100 MB on every
#: run of the same binary.
_PIN_CACHE: dict[tuple[str, int, int], str] = {}


def verify_runtime(runtime_path: Path, expected_sha256: str) -> None:
    """Verify the pinned runtime binary — raise on absence/mismatch.

    The pin is sha256 of the BINARY (not the archive), per the
    cascade-review correction (§B «правки (в)»). Absence and
    mismatch are the same failure class: :class:`SandboxUnavailableError`.
    """
    if not runtime_path.is_file() or not os.access(runtime_path, os.X_OK):
        raise SandboxUnavailableError("runtime_missing")
    stat = runtime_path.stat()
    key = (str(runtime_path), stat.st_size, stat.st_mtime_ns)
    actual = _PIN_CACHE.get(key)
    if actual is None:
        actual = file_sha256(runtime_path)
        _PIN_CACHE.clear()  # one binary identity at a time is enough
        _PIN_CACHE[key] = actual
    if actual != expected_sha256:
        raise SandboxUnavailableError("runtime_pin_mismatch")


@dataclass(frozen=True)
class SandboxLaunch:
    """Everything needed to launch ONE throwaway sandbox run."""

    runtime_path: Path
    expected_sha256: str
    v8_max_old_space_mb: int = 256
    bwrap_path: str | None = None  # None → auto-discover (missing → fail closed)

    def resolved_bwrap(self) -> str:
        path = self.bwrap_path or find_bwrap()
        if path is None or not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise SandboxUnavailableError("bwrap_missing")
        return path


@dataclass
class SandboxProcess:
    """A live throwaway sandbox child and its scratch tree.

    The bridge drives the protocol over ``stdin``/``stdout``; this
    object owns lifecycle (kill, reap, scratch cleanup) and the
    crash-classification inputs (exit code, signal, stderr tail).
    """

    argv: list[str]
    scratch: Path
    user_code_path: Path
    stdin: asyncio.StreamWriter
    stdout: asyncio.StreamReader
    process: asyncio.subprocess.Process
    wall_started: float
    bridge_killed: bool = False  # set by kill_tree (crash classification input)

    @property
    def runner_stderr_hint(self) -> str:
        """Bounded stderr tail for OPERATOR logs (never model-visible).

        The bridge fills this while reaping; empty until then.
        """
        return self._stderr_tail

    _stderr_tail: str = ""


def build_scratch(base: Path | None, code: str, *, run_id: str | None = None) -> Path:
    """Create the throwaway scratch tree with runner+stubs+user code.

    Deterministic layout (documented for the battery tests):
    ``runner.ts`` (static prelude), ``vesma_stubs.ts`` (pinned
    generation), ``user_code.ts`` (the agent's code wrapped in an
    async default export — plain statements, ``return`` allowed),
    ``home/`` (empty HOME), ``deno_cache/`` (DENO_DIR), ``run_id``
    (the A-4 handle — wave-2: lets the orphan janitor attribute a
    leaked scratch tree to its run and journal ``run_reaped``).
    """
    scratch = Path(tempfile.mkdtemp(prefix="vesma-codemode-", dir=str(base) if base else None))
    (scratch / "runner.ts").write_text(RUNNER_TS, encoding="utf-8")
    (scratch / "vesma_stubs.ts").write_text(STUBS_TS, encoding="utf-8")
    wrapped = (
        "// generated wrapper — the agent's code is the BODY of this function\n"
        "const vesma = (await import('./vesma_stubs.ts')).default;\n"
        "export default async function __vesmaRun(): Promise<unknown> {\n"
        f"{code}\n"
        "}\n"
    )
    (scratch / "user_code.ts").write_text(wrapped, encoding="utf-8")
    (scratch / "home").mkdir()
    (scratch / "deno_cache").mkdir()
    (scratch / "run_id").write_text(run_id or "", encoding="utf-8")
    return scratch


def build_argv(
    launch: SandboxLaunch,
    scratch: Path,
    *,
    host_mask_candidates: tuple[str, ...] = _MASK_CANDIDATES,
) -> list[str]:
    """Assemble the full ``env -i env … bwrap … deno …`` argv.

    The order IS the security argument: ro-bind / first, masks second
    (they win over the ro-bind), the runtime dir re-bound READ-ONLY
    after its prefix mask (it must stay visible), the scratch bound
    rw last (the only writable host path), ``--`` then the command.
    """
    bwrap = launch.resolved_bwrap()
    runtime_dir = launch.runtime_path.parent
    masks: list[str] = []
    for mount in mask_mount_points(host_mask_candidates):
        masks.extend(("--tmpfs", mount))
    env = [
        "/usr/bin/env",
        "-i",
        "PATH=/usr/bin:/bin",
        f"HOME={scratch / 'home'}",
        "TMPDIR=/tmp",
        f"DENO_DIR={scratch / 'deno_cache'}",
        "USER=sandbox",
        "LOGNAME=sandbox",
    ]
    bwrap_args = [
        bwrap,
        "--unshare-user",
        "--unshare-pid",
        "--unshare-net",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-cgroup-try",
        "--die-with-parent",
        # NOTE: no_new_privs is NOT a bwrap flag — bubblewrap applies
        # PR_SET_NO_NEW_PRIVS unconditionally on every launch (the
        # cascade-review «no_new_privs» is the PROPERTY, guaranteed by
        # using bwrap at all; probe §B-1 ran the same way).
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        *masks,
        "--dir",
        str(runtime_dir),
        "--ro-bind",
        str(runtime_dir),
        str(runtime_dir),
        "--bind",
        str(scratch),
        str(scratch),
        "--chdir",
        str(scratch),
        "--",
    ]
    deno_args = [
        str(launch.runtime_path),
        "run",
        "--no-prompt",
        f"--v8-flags=--max-old-space-size={launch.v8_max_old_space_mb}",
        str(scratch / "runner.ts"),
        stubs_version(),
    ]
    return [*env, *bwrap_args, *deno_args]


async def start_sandbox(
    launch: SandboxLaunch,
    code: str,
    *,
    scratch_base: Path | None = None,
    run_id: str | None = None,
) -> SandboxProcess:
    """Verify the pin, build the scratch, spawn the child (async).

    Raises :class:`SandboxUnavailableError` (fail-closed fallback signal)
    or ``OSError`` for genuine spawn failures — both are the bridge's
    ``sandbox_missing`` path, never a kernel crash. ``run_id`` rides the
    scratch (the orphan janitor's attribution file).
    """
    verify_runtime(launch.runtime_path, launch.expected_sha256)
    scratch = build_scratch(scratch_base, code, run_id=run_id)
    argv = build_argv(launch, scratch)
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    if process.stdin is None or process.stdout is None:
        # the PIPE contract guarantees both streams; if asyncio ever
        # violates it, kill the child and clean the scratch so NOTHING
        # leaks, then fail closed (the bridge's sanctioned fallback)
        process.kill()
        shutil.rmtree(scratch, ignore_errors=True)
        raise SandboxUnavailableError("sandbox_pipes_missing")
    return SandboxProcess(
        argv=argv,
        scratch=scratch,
        user_code_path=scratch / "user_code.ts",
        stdin=process.stdin,
        stdout=process.stdout,
        process=process,
        wall_started=time.monotonic(),
    )


async def kill_tree(sandbox: SandboxProcess) -> int:
    """SIGKILL the whole process group and reap it (§C-6 orphan rule).

    ``start_new_session=True`` made the child a session/group leader,
    so one ``killpg`` reaches bwrap AND deno. Idempotent.
    """
    import signal

    process = sandbox.process
    if not isinstance(process, asyncio.subprocess.Process):
        raise SandboxStateError("SandboxProcess built without a real subprocess handle")
    pid = process.pid
    if process.returncode is not None:
        # already reaped — the flag stays UNTOUCHED (a self-exited
        # child must classify honestly, not as a bridge kill)
        return process.returncode
    sandbox.bridge_killed = True
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:  # pragma: no cover — restricted uid maps
        process.kill()
    try:
        return await asyncio.wait_for(process.wait(), timeout=10.0)
    except TimeoutError:  # pragma: no cover — SIGKILL reaping
        return process.returncode if process.returncode is not None else -9


def cleanup_scratch(sandbox: SandboxProcess) -> None:
    """Delete the throwaway scratch tree (idempotent, best-effort)."""
    shutil.rmtree(sandbox.scratch, ignore_errors=True)


def classify_exit(returncode: int, *, bridge_killed: bool) -> str:
    """Map a child exit to its event class (born-final vocabulary).

    ``clean`` (0) / ``protocol_exit`` (1-127: an application exit —
    a runtime flag error, a panic path that still exits cleanly) /
    ``native_crash`` (signal death NOT caused by the bridge:
    negative rc from direct exec, OR the 128+signum exit-code
    convention — measured live: V8's heap FATAL exits with 133
    (SIGTRAP-class), the abort path with 134 (SIGABRT) — §4.3 alarm
    class) / ``bridge_kill`` (the bridge's own SIGKILL — caps, not a
    crash).
    """
    if bridge_killed:
        return "bridge_kill"
    if returncode == 0:
        return "clean"
    if returncode < 0 or returncode > 128:
        return "native_crash"
    return "protocol_exit"


__all__ = [
    "DENO_298_SHA256",
    "SandboxLaunch",
    "SandboxProcess",
    "SandboxStateError",
    "SandboxUnavailableError",
    "build_argv",
    "build_scratch",
    "classify_exit",
    "cleanup_scratch",
    "file_sha256",
    "find_bwrap",
    "kill_tree",
    "mask_mount_points",
    "start_sandbox",
    "verify_runtime",
]
