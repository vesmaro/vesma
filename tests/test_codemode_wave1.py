"""CodeMode wave 1 — protocol, stubs, sandbox mechanics, bridge enforcement.

Covers the ratified wave-1 acceptance surfaces that do NOT need the
security battery: the wire contract (frames/caps/handshake), the
deterministic stub generator (drift + P0 delete-class pins), the
sandbox launch mechanics (pin verification, constructed environment,
crash classification), the kill-switch latch, the fallback envelope
seam, the ``vesma_code`` tool seam and the parity invariant (bridge vs
direct dispatch — same JSON on EVERY phase-1 verb, §4.1/§5).

The security battery (cascade review §C, 10 families) lives in
``tests/test_codemode_battery.py``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest

from vesma.codemode import EXCLUDED_VERB_CLASSES, STUBBABLE_READ_VERBS, error_run
from vesma.codemode_bridge import BridgeCaps, CodeModeBridge, KillSwitch
from vesma.codemode_protocol import (
    FRAME_CAP_BYTES,
    PROTOCOL_VERSION,
    FrameParser,
    ProtocolEofError,
    ProtocolError,
    encode_frame,
    hello_message,
    parse_message,
    validate_hello,
)
from vesma.codemode_sandbox import (
    DENO_298_SHA256,
    SandboxLaunch,
    SandboxUnavailableError,
    build_argv,
    build_scratch,
    classify_exit,
    mask_mount_points,
    verify_runtime,
)
from vesma.codemode_stubs import (
    PHASE1_VERBS,
    RUNNER_TS,
    STUBS_TS,
    generate_api_reference,
    generate_stubs,
    stubs_version,
)

# ── helpers ───────────────────────────────────────────────────────────────────


class _EventRecorder:
    """A MetricsStore.record_codemode_event twin that remembers rows."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> int:
        self.rows.append(kwargs)
        return len(self.rows)

    def kinds(self) -> list[str]:
        return [row.get("kind", "") for row in self.rows]


def _excluded_verbs() -> list[str]:
    return sorted(v for vs in EXCLUDED_VERB_CLASSES.values() for v in vs)


def _camel(verb: str) -> str:
    """Mirror the generator's aggregate-key rule (vesma_ prefix dropped)."""
    parts = verb.split("_")[1:]
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


async def _live_tools() -> list[Any]:
    from vesma.mcp_server import _canonical_tools

    return await _canonical_tools()


# ── protocol: frames, caps, strict parsing, handshake ─────────────────────────


class TestProtocol:
    def test_frame_roundtrip(self) -> None:
        payload = json.dumps({"a": 1, "b": "text"}).encode("utf-8")
        frame = encode_frame(payload)
        assert frame[:8] == b"%08x" % len(payload)
        assert frame[8:9] == b"\n"
        parser = FrameParser()
        assert parser.feed(frame) == [payload]
        parser.feed_eof()  # clean boundary EOF is not a parse error

    def test_frame_like_text_in_payload_is_data(self) -> None:
        """§C-10 twin at the wire level: a payload containing frame
        syntax is carried VERBATIM — the parser reads the length, not
        delimiters."""
        hostile = b'00000019\n{"type":"call","id":999}\n more text'
        frame = encode_frame(hostile)
        parser = FrameParser()
        assert parser.feed(frame) == [hostile]
        assert parser.feed(frame) == [hostile]  # same bytes again, stable

    def test_encoder_refuses_over_cap(self) -> None:
        with pytest.raises(ValueError, match="exceeds cap"):
            encode_frame(b"x" * (FRAME_CAP_BYTES + 1))

    def test_parser_refuses_over_cap_before_payload(self) -> None:
        announce = b"%08x\n" % (FRAME_CAP_BYTES + 1)
        parser = FrameParser()
        with pytest.raises(ProtocolError, match="frame_too_large"):
            parser.feed(announce)

    def test_strict_garbage_is_protocol_error(self) -> None:
        parser = FrameParser()
        with pytest.raises(ProtocolError, match="frame_prefix_malformed"):
            parser.feed(b"garbage on the protocol channel\n")

    def test_truncated_frame_at_eof(self) -> None:
        frame = encode_frame(json.dumps({"x": 1}).encode("utf-8"))
        parser = FrameParser()
        parser.feed(frame[:12])  # full prefix + a partial payload
        with pytest.raises(ProtocolEofError):
            parser.feed_eof()
        # a truncated PREFIX is the same fail-closed family (stray bytes)
        parser2 = FrameParser()
        parser2.feed(frame[:6])
        with pytest.raises(ProtocolError):
            parser2.feed_eof()

    def test_parse_message_closed_type_set(self) -> None:
        with pytest.raises(ProtocolError, match="frame_not_json"):
            parse_message(b"not json")
        with pytest.raises(ProtocolError, match="frame_not_object"):
            parse_message(b"[1,2]")
        with pytest.raises(ProtocolError, match="unknown_message_type"):
            parse_message(b'{"type": "explode"}')
        msg = parse_message(b'{"type": "call", "id": 1}')
        assert msg["type"] == "call"

    def test_hello_validation_pair(self) -> None:
        msg = hello_message("deadbeefdeadbeef")
        assert msg["protocol"] == PROTOCOL_VERSION
        validate_hello(msg, expected_stubs_version="deadbeefdeadbeef")
        with pytest.raises(ProtocolError, match="handshake_stubs_mismatch"):
            validate_hello(msg, expected_stubs_version="other")
        bad = dict(msg, protocol=99)
        with pytest.raises(ProtocolError, match="handshake_protocol_mismatch"):
            validate_hello(bad, expected_stubs_version="deadbeefdeadbeef")


# ── stubs: determinism, drift, P0 pins ────────────────────────────────────────


class TestStubs:
    async def test_phase1_verbs_are_the_closed_read_set(self) -> None:
        assert tuple(sorted(STUBBABLE_READ_VERBS)) == PHASE1_VERBS
        assert len(PHASE1_VERBS) == 14

    async def test_generation_is_deterministic(self) -> None:
        tools = await _live_tools()
        assert generate_stubs(tools) == generate_stubs(tools)
        assert generate_api_reference(tools) == generate_api_reference(tools)

    async def test_drift_regenerated_equals_pinned(self) -> None:
        """The ratified drift test (§5, never cut): live schemas must
        regenerate the COMMITTED stubs byte-for-byte; any schema or
        description change forces a conscious re-pin."""
        tools = await _live_tools()
        assert generate_stubs(tools) == STUBS_TS

    async def test_delete_class_physically_not_generated(self) -> None:
        """P0 proof (§4.4 checklist 7, §C-9): no excluded verb exists
        as a generated SURFACE — no export function, no aggregate key,
        no args interface; the generator's verb universe is the closed
        read set. (Descriptions of read tools may mention delete verbs
        in prose — that is DATA, not a surface.)"""
        tools = await _live_tools()
        text = generate_stubs(tools)
        for verb in _excluded_verbs():
            interface = "".join(p[:1].upper() + p[1:] for p in verb.split("_")) + "Args"
            assert f"export function {verb}" not in text
            assert f"export interface {interface}" not in text
            assert f"{verb}:" not in text  # aggregate key
        # the pin holds against the COMMITTED text too
        for verb in _excluded_verbs():
            assert f"export function {verb}" not in STUBS_TS

    async def test_no_node_module_imports(self) -> None:
        """The node:zlib native-glue class is excluded by construction
        (cascade review A.3): neither the stubs nor the runner import
        any ``node:`` module."""
        for text, what in ((STUBS_TS, "stubs"), (RUNNER_TS, "runner")):
            for line in text.splitlines():
                stripped = line.strip()
                assert not stripped.startswith('import "node:'), what
                assert not stripped.startswith("import {"), what
                assert 'from "node:' not in stripped, what

    async def test_stubs_version_is_the_text_hash(self) -> None:
        import hashlib

        expected = hashlib.sha256(STUBS_TS.encode("utf-8")).hexdigest()[:16]
        assert stubs_version() == expected

    async def test_api_reference_lists_every_verb(self) -> None:
        tools = await _live_tools()
        ref = generate_api_reference(tools)
        for verb in PHASE1_VERBS:
            assert _camel(verb) in ref

    async def test_enum_schema_becomes_union_literal(self) -> None:
        tools = await _live_tools()
        text = generate_stubs(tools)
        assert '"raw" | "processing" | "processed" | "published" | "archived"' in text

    async def test_empty_args_get_empty_interface(self) -> None:
        tools = await _live_tools()
        text = generate_stubs(tools)
        assert "readonly __empty: unique symbol;" in text


# ── sandbox mechanics ─────────────────────────────────────────────────────────


class TestSandbox:
    def test_verify_runtime_missing(self, tmp_path: Path) -> None:
        with pytest.raises(SandboxUnavailableError, match="runtime_missing"):
            verify_runtime(tmp_path / "nope", DENO_298_SHA256)

    def test_verify_runtime_mismatch(self, tmp_path: Path) -> None:
        decoy = tmp_path / "decoy.bin"
        decoy.write_bytes(b"definitely not deno")
        decoy.chmod(0o755)  # executable but WRONG content → pin mismatch
        with pytest.raises(SandboxUnavailableError, match="runtime_pin_mismatch"):
            verify_runtime(decoy, DENO_298_SHA256)

    def test_verify_runtime_ok(self, codemode_runtime: Path) -> None:
        verify_runtime(codemode_runtime, DENO_298_SHA256)  # no raise

    def test_bwrap_missing_fails_closed(self) -> None:
        launch = SandboxLaunch(
            runtime_path=Path("/tmp/whatever"),
            expected_sha256="x",
            bwrap_path="/nonexistent/bwrap",
        )
        with pytest.raises(SandboxUnavailableError, match="bwrap_missing"):
            launch.resolved_bwrap()

    def test_mask_mount_points_symlink_collapses_to_realpath(self, tmp_path: Path) -> None:
        # Ostree layouts (the 2026-12-04 prod incident): /home is a symlink
        # to /var/home, and bwrap REFUSES a tmpfs mount on a symlink
        # destination ("Can't mount on symlink destination") — the naive
        # two-candidate list killed the child before handshake. The symlink
        # candidate must mount at its realpath target and collapse with the
        # twin candidate into ONE tmpfs; missing candidates stay skipped.
        real_home = tmp_path / "var_home"
        real_home.mkdir()
        home_link = tmp_path / "home"
        home_link.symlink_to(real_home)
        other = tmp_path / "var_tmp"
        other.mkdir()
        mounts = mask_mount_points(
            (str(home_link), str(real_home), str(other), str(tmp_path / "missing"))
        )
        assert mounts == [str(real_home), str(other)]

    def test_mask_mount_points_real_dirs_keep_order(self, tmp_path: Path) -> None:
        # No symlinks: every existing candidate mounts itself, in order —
        # the pre-incident behavior on plain (non-ostree) layouts.
        first = tmp_path / "aaa"
        first.mkdir()
        second = tmp_path / "bbb"
        second.mkdir()
        assert mask_mount_points((str(first), str(second))) == [str(first), str(second)]

    def test_argv_construction(self, tmp_path: Path) -> None:
        scratch = build_scratch(None, "return 1;")
        try:
            launch = SandboxLaunch(
                runtime_path=Path("/opt/deno/deno"),
                expected_sha256="x",
                v8_max_old_space_mb=192,
                bwrap_path="/usr/bin/bwrap",
            )
            argv = build_argv(launch, scratch)
            # constructed environment: NOTHING inherited (env -i)
            assert argv[0] == "/usr/bin/env"
            assert argv[1] == "-i"
            assert "PATH=/usr/bin:/bin" in argv
            assert f"HOME={scratch / 'home'}" in argv
            assert f"DENO_DIR={scratch / 'deno_cache'}" in argv
            # permissions: the ratified canon — NO permission flags at all
            assert "--no-prompt" in argv
            assert not [a for a in argv if a.startswith("--allow")]
            assert "--allow-none" not in argv  # the flag does not exist
            # process layer: namespaces + die-with-parent
            for flag in (
                "--unshare-user",
                "--unshare-pid",
                "--unshare-net",
                "--unshare-ipc",
                "--unshare-uts",
                "--die-with-parent",
            ):
                assert flag in argv
            # no_new_privs is a bwrap PROPERTY, not a flag
            assert "--no-new-privs" not in argv
            # sensitive prefixes masked; /tmp masked before the scratch bind
            assert argv.index("--tmpfs") > argv.index("--ro-bind")
            assert argv[argv.index("--tmpfs") + 1] in ("/tmp", "/var/tmp", "/home", "/var/home")
            # the runtime dir re-bound read-only after its prefix mask
            assert argv.count("--ro-bind") == 2
            # positional invariant: runtime re-bind AFTER ALL tmpfs masks
            # (last-occurrence comparison; list has no .rindex)
            reversed_argv = argv[::-1]
            last_tmpfs_mask = len(argv) - 1 - reversed_argv.index("--tmpfs")
            last_ro_bind = len(argv) - 1 - reversed_argv.index("--ro-bind")
            assert last_tmpfs_mask < last_ro_bind
            # the scratch is the ONLY rw bind
            assert argv.count("--bind") == 1
            # v8 memory cap
            assert "--v8-flags=--max-old-space-size=192" in argv
            # the runner + stubs version ride the command
            assert argv[-1] == stubs_version()
        finally:
            import shutil

            shutil.rmtree(scratch, ignore_errors=True)

    def test_scratch_layout_wraps_user_code(self) -> None:
        scratch = build_scratch(None, "const x = await vesma.stats({});\nreturn x;")
        try:
            assert (scratch / "runner.ts").is_file()
            assert (scratch / "vesma_stubs.ts").is_file()
            assert (scratch / "home").is_dir()
            assert (scratch / "deno_cache").is_dir()
            wrapped = (scratch / "user_code.ts").read_text(encoding="utf-8")
            assert "export default async function" in wrapped
            assert "const vesma" in wrapped
            assert "await vesma.stats({})" in wrapped
        finally:
            import shutil

            shutil.rmtree(scratch, ignore_errors=True)

    def test_classify_exit_table(self) -> None:
        assert classify_exit(0, bridge_killed=False) == "clean"
        assert classify_exit(1, bridge_killed=False) == "protocol_exit"
        assert classify_exit(127, bridge_killed=False) == "protocol_exit"
        assert classify_exit(-6, bridge_killed=False) == "native_crash"  # SIGABRT
        assert classify_exit(-11, bridge_killed=False) == "native_crash"  # SIGSEGV
        assert classify_exit(133, bridge_killed=False) == "native_crash"  # V8 OOM FATAL
        assert classify_exit(134, bridge_killed=False) == "native_crash"  # abort
        assert classify_exit(139, bridge_killed=False) == "native_crash"  # SEGV-as-exit
        assert classify_exit(-9, bridge_killed=True) == "bridge_kill"
        assert classify_exit(0, bridge_killed=True) == "bridge_kill"


# ── kill switch + fallback envelopes (no runtime needed) ──────────────────────


class TestKillSwitchAndFallback:
    def test_latch_first_reason_wins(self) -> None:
        switch = KillSwitch()
        assert not switch.tripped
        switch.trip("scan_refuse")
        assert switch.tripped and switch.reason == "scan_refuse"
        switch.trip("native_crash")
        assert switch.reason == "scan_refuse"  # the audit anchor

    def test_tripped_bridge_refuses_without_spawning(self) -> None:
        rec = _EventRecorder()
        bridge = CodeModeBridge(launch=None, events=rec)
        bridge.kill_switch.trip("scan_refuse")
        outcome = asyncio.run(bridge.run("return 1;"))
        assert outcome.envelope.status == "error"
        assert outcome.envelope.reason == "kill_switch"
        assert outcome.envelope.run_id  # A-4: run_id on EVERY envelope

    def test_empty_code_is_protocol_refusal(self) -> None:
        bridge = CodeModeBridge(launch=None)
        outcome = asyncio.run(bridge.run("   "))
        assert outcome.envelope.reason == "protocol_error"
        assert outcome.envelope.detail == "empty_code"

    def test_no_launch_is_sandbox_missing_fallback(self) -> None:
        rec = _EventRecorder()
        bridge = CodeModeBridge(launch=None, events=rec)
        outcome = asyncio.run(bridge.run("return 1;"))
        assert outcome.envelope.reason == "sandbox_missing"
        assert outcome.envelope.run_id
        assert "fallback" in rec.kinds()

    def test_pin_mismatch_is_sandbox_missing_fallback(self, tmp_path: Path) -> None:
        rec = _EventRecorder()
        decoy = tmp_path / "decoy.bin"
        decoy.write_bytes(b"not deno at all")
        decoy.chmod(0o755)
        launch = SandboxLaunch(runtime_path=decoy, expected_sha256="0" * 64)
        bridge = CodeModeBridge(launch=launch, events=rec)
        outcome = asyncio.run(bridge.run("return 1;"))
        assert outcome.envelope.reason == "sandbox_missing"
        assert outcome.envelope.detail == "runtime_pin_mismatch"
        assert "fallback" in rec.kinds()

    def test_outgoing_cap_violation(self) -> None:
        rec = _EventRecorder()
        bridge = CodeModeBridge(launch=None, events=rec)
        bridge.caps.max_output_chars = 10
        verdict = bridge._inspect_outgoing("run-1", "x" * 11, "vesma_stats")
        assert verdict == ("cap_violation", "output_cap")
        assert "cap_violation" in rec.kinds()

    def test_outgoing_scan_refuse_trips_switch(self) -> None:
        rec = _EventRecorder()
        bridge = CodeModeBridge(launch=None, events=rec, scanner=lambda _t: ["canary-hit"])
        verdict = bridge._inspect_outgoing("run-1", "anything", "vesma_stats")
        assert verdict == ("scan_refuse", "vesma_stats")
        assert "scan_refuse" in rec.kinds()
        assert "kill_switch" in rec.kinds()
        assert bridge.kill_switch.tripped

    def test_envelope_classes_closed_set(self) -> None:
        for reason in (
            "sandbox_missing",
            "protocol_error",
            "cap_violation",
            "scan_refuse",
            "kill_switch",
            "internal",
        ):
            env = error_run("rid", reason)
            assert env.to_dict()["reason"] == reason


# ── vesma_code tool seam ──────────────────────────────────────────────────────


class _FakeSettings:
    """Just enough Settings for the handler seam (stage OFF is the wave rule).

    Wave 2: the fake mirrors the config defaults the bridge wiring
    reads (cache/M6/batch fields) — the handler builds the bridge even
    on the stage-off refusal path.
    """

    class _Cfg:
        enabled = True
        execution_stage = "off"
        enabled_agents: ClassVar[list[str]] = []  # per-agent stage policy (enablement slice)
        sandbox_deno_path = ""
        sandbox_deno_sha256 = "0" * 64
        wall_time_sec = 30
        per_call_timeout_sec = 10
        max_steps = 200
        v8_max_old_space_mb = 256
        cache_ttl_sec = 120
        cache_max_entries = 256
        max_batch_ops = 50
        m6_zombie_max_per_window = 10
        m6_cap_overrun_max_per_window = 20
        m6_window_sec = 300

    class _Hooks:
        max_output_chars = 1_048_576

    def __init__(self) -> None:
        self.codemode = self._Cfg()
        self.hooks = self._Hooks()


class TestToolSeam:
    async def test_manifest_has_vesma_code_with_api_reference(self) -> None:
        from vesma.mcp_server import list_tools

        tools = await list_tools()
        names = [t.name for t in tools]
        assert "vesma_code" in names
        tool = next(t for t in tools if t.name == "vesma_code")
        # the wire contract is «code OR operations» (board 76ec02b3 — a
        # top-level required:["code"] made clients reject the batch mode
        # client-side; NO top-level required lets the empty call reach
        # the handler, which answers protocol_error/missing_code).
        assert "required" not in tool.input_schema
        # the docstring API digest rides the description
        for verb in PHASE1_VERBS:
            assert _camel(verb) in tool.description
        assert "sandbox_missing" in tool.description

    async def test_stage_off_returns_clean_fallback_envelope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The envelope is machine JSON with NO reminder/notice suffix —
        the harness parses {status, reason, run_id, detail} (§4.1)."""
        from vesma.mcp_server import call_tool

        mgr = MagicMock()
        mgr.settings = _FakeSettings()
        mgr.record_codemode_event = _EventRecorder()
        monkeypatch.setattr("vesma.mcp_server.get_manager", lambda: mgr)
        result = await call_tool("vesma_code", {"code": "return 1"})
        envelope = json.loads(result[0].text)
        assert envelope["status"] == "error"
        assert envelope["reason"] == "sandbox_missing"
        assert envelope["detail"] == "execution_stage_off"
        assert envelope["run_id"]
        assert set(envelope) == {"status", "reason", "run_id", "detail"}

    async def test_disabled_flag_refuses_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from vesma.mcp_server import call_tool

        mgr = MagicMock()
        mgr.settings = _FakeSettings()
        mgr.settings.codemode.enabled = False
        mgr.record_codemode_event = _EventRecorder()
        monkeypatch.setattr("vesma.mcp_server.get_manager", lambda: mgr)
        result = await call_tool("vesma_code", {"code": "return 1"})
        envelope = json.loads(result[0].text)
        assert envelope["reason"] == "sandbox_missing"
        assert envelope["detail"] == "codemode_disabled"


# ── parity: bridge vs direct dispatch, same JSON on EVERY verb ────────────────


def _parity_args(repo: Path) -> dict[str, dict[str, Any]]:
    return {
        "vesma_search": {"query": "probe"},
        "vesma_list_recent": {"limit": 5},
        "vesma_list_tags": {},
        "vesma_list_graph_projects": {"agent": "parity-agent"},
        "vesma_search_graph": {"project_id": "parity", "query": "add", "agent": "parity-agent"},
        "vesma_get_file_outline": {
            "project_id": "parity",
            "path": "calc.py",
            "agent": "parity-agent",
        },
        "vesma_get_code_snippet": {
            "project_id": "parity",
            "path": "calc.py",
            "start_line": 1,
            "end_line": 10,
            "agent": "parity-agent",
        },
        "vesma_trace_path": {"project_id": "parity", "qname": "add", "agent": "parity-agent"},
        "vesma_check_graph_coverage": {
            "project_id": "parity",
            "paths": ["calc.py"],
            "agent": "parity-agent",
        },
        "vesma_project_graph_status": {"project_id": "parity", "agent": "parity-agent"},
        "vesma_get_graph_schema": {"agent": "parity-agent"},
        "vesma_recall_context": {"project": "parity"},
        "vesma_stats": {},
        "vesma_retrieve": {"hash": "0" * 64},
    }


@pytest.fixture
def parity_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    codemode_runtime: Path,
) -> CodeModeBridge:
    """A REAL manager + the REAL _dispatch behind the bridge, plus a
    registered/indexed mini repo so every graph verb returns data."""
    from vesma.config import Settings
    from vesma.manager import MemoryManager
    from vesma.mcp_server import _dispatch

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname = 'parity'\n", encoding="utf-8")
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n",
        encoding="utf-8",
    )
    settings = Settings(
        **{
            "vesma": {
                "vault_path": str(tmp_path / "vault"),
                "data_dir": str(tmp_path / "data"),
                "db_name": "test.db",
            },
            "scanner": {"enabled": False},
        }
    )
    settings.resolve_paths()
    mgr = MemoryManager(settings)
    mock_embedder = MagicMock()
    mock_embedder.embed.return_value = [0.1] * 384
    mgr._embedder = mock_embedder
    monkeypatch.setattr("vesma.mcp_server.get_manager", lambda: mgr)

    asyncio.run(
        _dispatch(
            "vesma_register_project",
            {"project_id": "parity", "root": str(repo), "agent": "parity-agent"},
        )
    )
    asyncio.run(_dispatch("vesma_index_project", {"project_id": "parity", "agent": "parity-agent"}))

    launch = SandboxLaunch(
        runtime_path=codemode_runtime,
        expected_sha256=DENO_298_SHA256,
        v8_max_old_space_mb=256,
    )
    return CodeModeBridge(
        caps=BridgeCaps(wall_time_sec=30.0, per_call_timeout_sec=10.0, max_output_chars=200_000),
        launch=launch,
        dispatch=_dispatch,
        events=lambda **_kw: None,
        verbs=lambda **_kw: None,
        scratch_base=tmp_path,
    )


@pytest.mark.parametrize("verb", sorted(STUBBABLE_READ_VERBS))
async def test_parity_bridge_vs_direct_same_json(
    verb: str,
    parity_env: CodeModeBridge,
    tmp_path: Path,
) -> None:
    """§4.1 ratified parity invariant — on EVERY phase-1 verb the
    sandbox call delivers the same JSON the direct dispatch delivers."""
    from vesma.mcp_server import _dispatch

    args = _parity_args(tmp_path / "repo")[verb]
    try:
        direct = await _dispatch(verb, dict(args))
    except Exception as exc:
        # the direct path RAISES: the sandbox must see the SAME
        # exception class (as data — the runner's bounded error result)
        outcome = await parity_env.run(
            f"let r = null;\n"
            f"try {{ r = await vesma.{_camel(verb)}({json.dumps(args)}); }}\n"
            f"catch (e) {{ return {{ thrown: String(e.message) }}; }}\n"
            f"return {{ value: r }};"
        )
        assert outcome.envelope.status == "ok"
        assert outcome.output == {"thrown": type(exc).__name__}
        return
    outcome = await parity_env.run(f"return await vesma.{_camel(verb)}({json.dumps(args)});")
    assert outcome.envelope.status == "ok", outcome.envelope.to_dict()
    if isinstance(direct, str):
        # string results travel verbatim (the stub hands raw text back)
        assert outcome.output == direct
        return
    canonical = json.dumps(direct, default=str, ensure_ascii=False)
    if verb == "vesma_list_graph_projects":
        # the project-graph REGISTRY is shared across the whole suite
        # (PG0): other tests register their own projects and the shared
        # store can change between this test's two calls. Parity is the
        # invariant «same query state → same JSON», so the comparison
        # takes the fixture-owned slice of the registry on both sides.
        def _own_slice(res: dict[str, Any]) -> dict[str, Any]:
            return {
                **res,
                "projects": [p for p in res.get("projects", []) if p.get("project") == "parity"],
            }

        assert _own_slice(outcome.output) == _own_slice(json.loads(canonical))
        return
    assert outcome.output == json.loads(canonical)


# ── journal: 100 % ledger on the codemode_events table ────────────────────────


async def test_journal_records_run_and_calls(codemode_runtime: Path, tmp_path: Path) -> None:
    from vesma.metrics.sink import MetricsStore

    db = tmp_path / "sidecar.sqlite"
    store = MetricsStore(db)
    launch = SandboxLaunch(
        runtime_path=codemode_runtime,
        expected_sha256=DENO_298_SHA256,
    )

    async def dispatch(verb: str, args: dict[str, Any]) -> Any:
        return {"verb": verb}

    bridge = CodeModeBridge(
        caps=BridgeCaps(wall_time_sec=30.0),
        launch=launch,
        dispatch=dispatch,
        events=store.record_codemode_event,
        verbs=lambda **_kw: None,
        scratch_base=tmp_path,
    )
    outcome = await bridge.run("""
        await vesma.stats({});
        await vesma.listTags({});
        return "done";
    """)
    assert outcome.envelope.status == "ok"
    kinds: dict[str, int] = {}
    for row in _fetch_codemode_events(db):
        kinds[row[0]] = kinds.get(row[0], 0) + 1
    assert kinds.get("run") == 1
    assert kinds.get("tool_call") == 2


def _fetch_codemode_events(db: Path) -> list[tuple[Any, ...]]:
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT kind, run_id, verb, output_chars_post_cap FROM codemode_events"
        ).fetchall()
    finally:
        conn.close()


def test_config_pin_matches_sandbox_constant() -> None:
    """The config default pin and the sandbox module constant are ONE
    pin — a drift between them would silently change what «the
    ratified runtime» means depending on which surface a reader
    trusts."""
    from vesma.codemode_sandbox import DENO_298_SHA256
    from vesma.config import CodeModeConfig

    assert CodeModeConfig().sandbox_deno_sha256 == DENO_298_SHA256
