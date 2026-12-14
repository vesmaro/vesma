"""Slice B1.1 (ADR-0053 wave B1/B2): the zcode hook assets.

``contrib/zcode-hooks`` ships two PROD asset scripts the owner wires into
the zcode user config (the runbook carries the snippet):
``vesma-turn-usage-sender.py`` (Stop → POST /signals/turn-usage) and
``vesma-posttooluse-ccr.py`` (PostToolUse → POST /hooks/post_tool_call →
additionalContext). These tests pin their contracts:

* the sender's rollout→turn extraction, the ``TurnUsageSignalIn`` batch
  shape, the tmpfs ledger dedup, and the fail-open contract;
* the wrapper's HookJSONOutput envelope, structured-output
  normalization, and the deadline (empty success on timeout);
* integration legs: a sender batch POSTs 202 against the REAL app and a
  replay dedups (plus shadow coverage rows land); full-HTTP-path tests
  ride a programmable dummy upstream on an ephemeral port (the
  ``test_mcp_injector`` staging practice).

Every leg is hermetic: tmp_path for rollout/ledger/token, monkeypatched
env, no real network, no real credentials anywhere.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

CONTRIB = Path(__file__).resolve().parents[1] / "contrib" / "zcode-hooks"


def _load_module(filename: str, module_name: str) -> Any:
    """Load a contrib hook script as a module (they are stdlib-only files)."""
    spec = importlib.util.spec_from_file_location(module_name, CONTRIB / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sender = _load_module("vesma-turn-usage-sender.py", "b11_turn_usage_sender")
ccr = _load_module("vesma-posttooluse-ccr.py", "b11_posttooluse_ccr")

# ── synthetic fixtures ─────────────────────────────────────────────────────


def _rollout_line(
    turn_id: str,
    request_id: str,
    *,
    completed: str,
    model: str = "GLM-Test",
    input: int = 100,
    cached_read: int = 0,
    cached_write: int = 0,
    output: int = 10,
    with_usage: bool = True,
) -> dict[str, Any]:
    """One model-io rollout line (the live shape, minimal content)."""
    line: dict[str, Any] = {
        "attempt": 1,
        "completedAt": completed,
        "durationMs": 900,
        "model": {"modelId": model, "providerId": "test"},
        "querySource": "user",
        "request": {"body": {"model": model}},
        "requestId": request_id,
        "response": {
            "finishReason": "stop",
            "modelId": model,
            "responseId": f"resp-{request_id}",
            "text": "ok",
            "toolCalls": [],
        },
        "sessionId": "sess_test",
        "startedAt": completed,
        "traceId": "trace-1",
        "turnId": turn_id,
        "type": "model-io",
    }
    if with_usage:
        line["response"]["usage"] = {
            "inputTokens": input,
            "cacheReadTokens": cached_read,
            "cacheWriteTokens": cached_write,
            "outputTokens": output,
            "totalTokens": input + output,
        }
    return line


def _write_rollout(directory: Path, lines: list[dict[str, Any] | str]) -> Path:
    path = directory / "model-io-sess_test.jsonl"
    path.write_text(
        "\n".join(ln if isinstance(ln, str) else json.dumps(ln) for ln in lines) + "\n",
        encoding="utf-8",
    )
    return path


def _stdin(payload: str) -> Any:
    """A stdin stand for the hook-runner pipe.

    Every hook invocation is a FRESH process with a fresh pipe, so the
    stand answers every ``read()`` with the same payload (a BytesIO would
    be consumed by the first main() call and break the retry legs).
    """

    class _Stdin:
        data = payload.encode("utf-8")

        @property
        def buffer(self) -> _Stdin:
            return self

        def read(self) -> bytes:
            return self.data

    return _Stdin()


# ── sender: extraction + batch shaping ─────────────────────────────────────


class TestBuildTurns:
    def test_groups_by_turn_sums_requests_and_orders_by_ts(self) -> None:
        entries = [
            _rollout_line("t1", "r1", completed="2026-12-04T10:00:01.000Z", input=10, output=1),
            _rollout_line("t1", "r2", completed="2026-12-04T10:00:02.000Z", input=20, output=2),
            _rollout_line(
                "t2",
                "r3",
                completed="2026-12-04T10:01:00.000Z",
                model="Other-M",
                input=30,
                cached_read=5,
                cached_write=7,
                output=3,
            ),
        ]
        turns = sender.build_turns(entries)
        assert [t["turn_id"] for t in turns] == ["t1", "t2"]  # ordered by ts
        t1, t2 = turns
        assert t1["input"] == 30 and t1["output"] == 3  # summed over requests
        assert t1["requests"] == 2
        assert t1["model"] == "GLM-Test"  # the LAST request's model
        assert t1["status"] == "completed" and t1["reasoning"] == 0
        from datetime import datetime

        assert t1["ts"] == datetime.fromisoformat("2026-12-04T10:00:02.000+00:00").timestamp()
        assert t2["requests"] == 1 and t2["model"] == "Other-M"
        assert t2["cached_read"] == 5 and t2["cached_write"] == 7

    def test_skips_malformed_and_usageless_lines(self) -> None:
        entries = [
            _rollout_line("t1", "r1", completed="2026-12-04T10:00:01.000Z"),
            _rollout_line("t2", "r2", completed="2026-12-04T10:00:02.000Z", with_usage=False),
        ]
        turns = sender.build_turns(entries)  # the usage-less entry never arrives here
        assert [t["turn_id"] for t in turns] == ["t1"]

    def test_iter_usage_entries_drops_malformed_jsonl(self, tmp_path: Path) -> None:
        path = _write_rollout(
            tmp_path,
            [
                "{not json at all",
                _rollout_line("t1", "r1", completed="2026-12-04T10:00:01.000Z"),
                "[]",  # not an object
            ],
        )
        entries = list(sender.iter_usage_entries(path))
        assert len(entries) == 1
        assert entries[0]["requestId"] == "r1"

    def test_batch_shape_matches_the_rest_contract(self) -> None:
        turns = sender.build_turns(
            [_rollout_line("t1", "r1", completed="2026-12-04T10:00:01.000Z")]
        )
        body = {"harness_id": sender.HARNESS_ID, "session": "sess_test", "turns": turns}
        assert body["harness_id"] == "zcode"
        assert set(turns[0]) == {
            "turn_id",
            "ts",
            "model",
            "status",
            "input",
            "cached_read",
            "cached_write",
            "output",
            "reasoning",
            "requests",
        }


# ── sender: the tmpfs ledger ────────────────────────────────────────────────


class TestLedger:
    def test_save_load_roundtrip(self, tmp_path: Path) -> None:
        path = tmp_path / "led.json"
        sender.save_ledger(path, {"a", "b"})
        assert sender.load_ledger(path) == {"a", "b"}

    def test_load_missing_file_yields_empty(self, tmp_path: Path) -> None:
        assert sender.load_ledger(tmp_path / "absent.json") == set()

    def test_cap_drops_oldest(self, tmp_path: Path) -> None:
        path = tmp_path / "led.json"
        sender.save_ledger(path, {f"t{i}" for i in range(sender.LEDGER_MAX_IDS + 50)})
        loaded = sender.load_ledger(path)
        assert len(loaded) == sender.LEDGER_MAX_IDS
        assert "t0" not in loaded and f"t{sender.LEDGER_MAX_IDS + 49}" in loaded


# ── sender: main() orchestration (fail-open + dedup) ───────────────────────


@pytest.fixture
def sender_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Hermetic env: rollout/ledger/token/log all inside tmp_path."""
    rollout_dir = tmp_path / "rollout"
    rollout_dir.mkdir()
    monkeypatch.setenv("VESMA_ZCODE_ROLLOUT_DIR", str(rollout_dir))
    monkeypatch.setenv("VESMA_TURN_USAGE_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("VESMA_AGENT_TOKEN_FILE", str(tmp_path / "no-such-token"))
    monkeypatch.setenv("VESMA_TURN_USAGE_LOG", str(tmp_path / "sender.log"))
    monkeypatch.delenv("VESMA_API_URL", raising=False)
    # the harness exports its OWN session in this env — never let it win
    monkeypatch.delenv("ZCODE_SESSION_ID", raising=False)
    monkeypatch.setattr("sys.stdin", _stdin('{"session_id": "sess_test", "cwd": "/w/proj"}'))
    return rollout_dir


class TestSenderMain:
    def test_sends_batch_ledgers_and_dedups_next_stop(
        self, sender_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_rollout(
            sender_env,
            [
                _rollout_line("t1", "r1", completed="2026-12-04T10:00:01.000Z"),
                _rollout_line("t2", "r2", completed="2026-12-04T10:01:01.000Z"),
            ],
        )
        calls: list[dict[str, Any]] = []
        with patch.object(
            sender, "post_batch", return_value=(202, '{"accepted": 2, "deduped": 0}')
        ) as post:
            assert sender.main() == 0
            assert post.call_count == 1
            calls.append(post.call_args)
            # the replayed Stop: everything already in the ledger → no POST
            assert sender.main() == 0
            assert post.call_count == 1
        body = calls[0].args[1]
        assert body["harness_id"] == "zcode"
        assert body["session"] == "sess_test"
        assert body["project"] == "proj"  # workspace basename
        assert body["agent"] == "zcode"
        assert [t["turn_id"] for t in body["turns"]] == ["t1", "t2"]
        ledger = sender.ledger_path("sess_test")
        assert sender.load_ledger(ledger) == {"t1", "t2"}

    def test_failed_send_keeps_ledger_clean_and_retries(self, sender_env: Path) -> None:
        _write_rollout(
            sender_env,
            [_rollout_line("t1", "r1", completed="2026-12-04T10:00:01.000Z")],
        )
        with patch.object(sender, "post_batch", side_effect=OSError("core down")):
            assert sender.main() == 0  # fail-open
        assert sender.load_ledger(sender.ledger_path("sess_test")) == set()
        log_text = Path(sender.os.environ["VESMA_TURN_USAGE_LOG"]).read_text(encoding="utf-8")
        assert "send failed" in log_text and "OSError" in log_text
        with patch.object(
            sender, "post_batch", return_value=(202, '{"accepted": 1, "deduped": 0}')
        ) as post:
            assert sender.main() == 0  # the next Stop retries the chunk
            assert post.call_count == 1
        assert sender.load_ledger(sender.ledger_path("sess_test")) == {"t1"}

    def test_fail_open_on_garbage_stdin(self, sender_env: Path) -> None:
        import sys

        monkey_stdin = _stdin("total garbage")
        monkeypatch_stdin = patch.object(sys, "stdin", monkey_stdin)
        with monkeypatch_stdin, patch.object(sender, "post_batch") as post:
            assert sender.main() == 0
            assert post.call_count == 0

    def test_no_send_without_rollout_file(self, sender_env: Path) -> None:
        with patch.object(sender, "post_batch") as post:
            assert sender.main() == 0  # session has no rollout yet
            assert post.call_count == 0


# ── wrapper: normalization + envelope + deadline ───────────────────────────


class TestWrapperUnit:
    def test_normalize_output_passes_strings_and_serializes_structures(self) -> None:
        assert ccr.normalize_output({"tool_response": "raw text"}) == "raw text"
        structured = {"b": 2, "a": [1, 2]}
        out = ccr.normalize_output({"toolResponse": structured})
        assert out == json.dumps(structured, ensure_ascii=False, sort_keys=True, default=str)
        assert ccr.normalize_output({"tool_response": 42}) == "42"
        assert ccr.normalize_output({"tool_response": None}) is None
        assert ccr.normalize_output({"tool_response": ""}) is None

    def test_envelope_is_hook_json_output_additional_context(self) -> None:
        envelope = ccr.build_context_envelope("[compressed: abc] body")
        assert envelope == {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": "[compressed: abc] body",
            }
        }


class TestNoGainGuard:
    """The B1.5 client-side defense-in-depth (defect 1611406c): the
    envelope goes out ONLY for a genuinely shorter compressed body over
    the size floor — computed from the bytes THIS wrapper sent, never
    from a server-declared field."""

    def test_zero_compression_is_suppressed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS", raising=False)
        monkeypatch.delenv("VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO", raising=False)
        raw = "structured tool output " * 120  # 2,640 chars
        assert ccr.is_no_gain(raw, raw) is True  # ≈0% compression
        assert ccr.is_no_gain(raw, raw + "\n[compressed: h]") is True  # bigger than raw

    def test_ninety_percent_compression_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS", raising=False)
        monkeypatch.delenv("VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO", raising=False)
        raw = "structured tool output " * 120  # 2,640 chars
        compressed = "[compressed: h | 2640→264 chars]\n" + "x" * 235  # ~10% of raw
        assert ccr.is_no_gain(raw, compressed) is False

    def test_below_the_floor_suppresses_even_at_a_good_ratio(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS", raising=False)
        monkeypatch.delenv("VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO", raising=False)
        assert ccr.is_no_gain("tiny raw", "t") is True

    def test_floor_env_knob_respected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS", "4")
        monkeypatch.delenv("VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO", raising=False)
        assert ccr.is_no_gain("tiny raw", "t") is False  # 9 chars ≥ 4, ratio 1/9

    def test_ratio_env_knob_respected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        raw = "structured tool output " * 120
        sixty = "x" * int(0.6 * len(raw))
        thirty = "x" * int(0.3 * len(raw))
        monkeypatch.delenv("VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS", raising=False)
        monkeypatch.setenv("VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO", "0.5")
        assert ccr.is_no_gain(raw, sixty) is True  # 60% of raw > 0.5
        assert ccr.is_no_gain(raw, thirty) is False  # 30% of raw ≤ 0.5


@pytest.fixture
def ccr_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VESMA_AGENT_TOKEN_FILE", str(tmp_path / "no-such-token"))
    monkeypatch.delenv("VESMA_API_URL", raising=False)
    monkeypatch.delenv("VESMA_POSTTOOLUSE_TIMEOUT_S", raising=False)
    # B1.5 hermeticity: the no-gain guard knobs resolve to their DEFAULTS
    # (2,048 chars floor / 0.8 ratio) — envelope-flowing tests below use
    # genuinely compressible payloads.
    monkeypatch.delenv("VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS", raising=False)
    monkeypatch.delenv("VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO", raising=False)
    monkeypatch.setenv("ZCODE_SESSION_ID", "sess_test")
    # B1.3 hermeticity: the wrapper's counter ledger + failure log live in
    # tmp_path — the REAL $XDG_RUNTIME_DIR tmpfs is never touched by tests.
    monkeypatch.setenv("VESMA_CODEMODE_CHANNEL_LEDGER_DIR", str(tmp_path / "channel-ledger"))
    monkeypatch.setenv("VESMA_CODEMODE_CHANNEL_LOG", str(tmp_path / "channel.log"))
    monkeypatch.delenv("VESMA_CODEMODE_SIGNAL_EVERY_CALLS", raising=False)
    monkeypatch.delenv("VESMA_CODEMODE_SIGNAL_EVERY_SEC", raising=False)
    monkeypatch.setattr(
        "sys.stdin",
        _stdin(json.dumps({"tool_name": "Bash", "tool_response": "big output", "cwd": "/w/proj"})),
    )


class TestWrapperMain:
    def test_success_prints_envelope_once(
        self, ccr_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # B1.5: the payload clears the no-gain guard (a realistic
        # over-the-floor output compressed to a marker-headed body).
        big = "structured tool output " * 120  # 2,640 chars > 2,048
        monkeypatch.setattr(
            "sys.stdin",
            _stdin(json.dumps({"tool_name": "Bash", "tool_response": big, "cwd": "/w/proj"})),
        )
        with (
            patch.object(
                ccr, "post_hook", return_value={"compressed_text": "[compressed: h] body"}
            ) as post,
            patch.object(ccr.sys, "stdout", io.StringIO()) as out,
        ):
            assert ccr.main() == 0
            posted = post.call_args.args[1]
            assert posted["session"] == "sess_test"
            assert posted["project"] == "proj"
            assert posted["agent"] == "zcode"
            assert posted["tool_name"] == "Bash"
            assert posted["output_text"] == big
            assert posted["auto_compress"] is True
            envelope = json.loads(out.getvalue())
        assert envelope["hookSpecificOutput"]["additionalContext"] == "[compressed: h] body"
        assert envelope["hookSpecificOutput"]["hookEventName"] == "PostToolUse"

    def test_no_compressed_text_prints_nothing(self, ccr_env: None) -> None:
        with (
            patch.object(ccr, "post_hook", return_value={"auto_compress": False, "note": "off"}),
            patch.object(ccr.sys, "stdout", io.StringIO()) as out,
        ):
            assert ccr.main() == 0
            assert out.getvalue() == ""

    def test_timeout_and_errors_print_nothing_exit_zero(self, ccr_env: None) -> None:
        with (
            patch.object(ccr, "post_hook", side_effect=TimeoutError("deadline")),
            patch.object(ccr.sys, "stdout", io.StringIO()) as out,
        ):
            assert ccr.main() == 0
            assert out.getvalue() == ""

    def test_blown_deadline_skips_the_call_entirely(
        self, ccr_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VESMA_POSTTOOLUSE_TIMEOUT_S", "0.05")
        with (
            patch.object(ccr, "post_hook") as post,
            patch.object(ccr.sys, "stdout", io.StringIO()) as out,
        ):
            assert ccr.main() == 0  # remaining < MIN_HTTP_TIMEOUT_S → skip
            assert post.call_count == 0
            assert out.getvalue() == ""


# ── wrapper: the B1.3 channel counters + the tool-calls signal ─────────────


class TestWrapperTransportClassification:
    def test_classes_map_to_the_closed_slug_domain(self) -> None:
        from urllib import error as urlerror

        class _HE(urlerror.HTTPError):
            def __init__(self, code: int) -> None:
                super().__init__("http://x", code, "msg", None, None)

        assert ccr.classify_transport_error(_HE(503)) == "http_5xx"
        assert ccr.classify_transport_error(_HE(422)) == "http_4xx"
        assert ccr.classify_transport_error(TimeoutError()) == "timeout"
        assert (
            ccr.classify_transport_error(urlerror.URLError(reason=OSError(111, "x")))
            == "connection_error"
        )
        assert ccr.classify_transport_error(ValueError("x")) == "transport_error"


class TestWrapperChannelLedger:
    def test_ledger_roundtrip_and_persistence(self, tmp_path: Path) -> None:
        path = tmp_path / "channel-sess.json"
        ledger = ccr.load_channel_ledger(path)  # missing → fresh
        assert ledger["signal_seq"] == 0 and ledger["window"]["n"] == 0
        ccr.record_attempt(ledger, None)
        ccr.record_attempt(ledger, "timeout")
        ccr.save_channel_ledger(path, ledger)
        back = ccr.load_channel_ledger(path)
        assert back["window"]["n"] == 2
        assert back["window"]["transport_errors"] == 1
        assert back["window"]["reasons"] == {"timeout": 1}

    def test_new_session_starts_fresh_counters(self, tmp_path: Path) -> None:
        # restart semantics: a NEW session id → a NEW ledger file → fresh n
        first = ccr.channel_ledger_path("sess-a")
        second = ccr.channel_ledger_path("sess-b")
        assert first != second
        ledger = ccr.load_channel_ledger(first)
        ccr.record_attempt(ledger, None)
        ccr.save_channel_ledger(first, ledger)
        fresh = ccr.load_channel_ledger(second)
        assert fresh["window"]["n"] == 0

    def test_should_send_signal_calls_then_age(self, tmp_path: Path) -> None:
        path = tmp_path / "channel-sess.json"
        ledger = ccr.load_channel_ledger(path)
        assert not ccr.should_send_signal(ledger, time.time())
        for _ in range(ccr.SIGNAL_EVERY_CALLS):
            ccr.record_attempt(ledger, None)
        assert ccr.should_send_signal(ledger, time.time())
        # the age leg: a single call in a stale window
        ledger2 = ccr.load_channel_ledger(path)
        ledger2["window"]["n"] = 1
        ledger2["window"]["since_ts"] = time.time() - (ccr.SIGNAL_EVERY_SEC + 5)
        assert ccr.should_send_signal(ledger2, time.time())


class TestWrapperMainChannel:
    def test_success_counts_n_and_persists(
        self, ccr_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        big = "structured tool output " * 120  # clears the B1.5 floor
        monkeypatch.setattr(
            "sys.stdin",
            _stdin(json.dumps({"tool_name": "Bash", "tool_response": big, "cwd": "/w/proj"})),
        )
        with (
            patch.object(ccr, "post_hook", return_value={"compressed_text": "[c] x"}),
            patch.object(ccr.sys, "stdout", io.StringIO()),
        ):
            assert ccr.main() == 0
        ledger = ccr.load_channel_ledger(ccr.channel_ledger_path("sess_test"))
        assert ledger["window"]["n"] == 1
        assert ledger["window"]["transport_errors"] == 0
        assert ledger["window"]["reasons"] == {}

    def test_transport_error_counts_class_and_no_envelope(self, ccr_env: None) -> None:
        with (
            patch.object(ccr, "post_hook", side_effect=TimeoutError("deadline")),
            patch.object(ccr.sys, "stdout", io.StringIO()) as out,
        ):
            assert ccr.main() == 0
            assert out.getvalue() == ""  # fail-open: silence, exit 0
        ledger = ccr.load_channel_ledger(ccr.channel_ledger_path("sess_test"))
        assert ledger["window"]["n"] == 1
        assert ledger["window"]["transport_errors"] == 1
        assert ledger["window"]["reasons"] == {"timeout": 1}


class TestWrapperNoGainGuardMain:
    """B1.5: the guard suppresses the envelope and the skip is counted
    LOCALLY under ``no_gain`` (not silent, and NOT a transport error —
    the attempt reached the core and was answered); n stays honest."""

    def test_guard_failure_suppresses_envelope_and_counts_no_gain(self, ccr_env: None) -> None:
        # default guard knobs: "big output" (11 chars) is below the
        # 2,048 floor — the server "compressed" happily, the client
        # refuses to duplicate it.
        with (
            patch.object(
                ccr, "post_hook", return_value={"compressed_text": "[compressed: h] body"}
            ) as post,
            patch.object(ccr.sys, "stdout", io.StringIO()) as out,
        ):
            assert ccr.main() == 0
            assert out.getvalue() == "", "a no-gain envelope must not be emitted"
            assert post.call_count == 1, "the attempt happened — n counts it"
        ledger = ccr.load_channel_ledger(ccr.channel_ledger_path("sess_test"))
        assert ledger["window"]["n"] == 1, "honest n: the attempt still counts"
        assert ledger["window"]["transport_errors"] == 0, "nothing transport-shaped failed"
        assert ledger["window"]["reasons"] == {"no_gain": 1}

    def test_server_skip_reason_response_emits_nothing(self, ccr_env: None) -> None:
        """A server-side no_gain skip carries no compressed_text — the
        wrapper emits nothing (the server owns that ledger row)."""
        with (
            patch.object(
                ccr,
                "post_hook",
                return_value={"compressed": False, "skip_reason": "no_gain", "unscanned": True},
            ),
            patch.object(ccr.sys, "stdout", io.StringIO()) as out,
        ):
            assert ccr.main() == 0
            assert out.getvalue() == ""
        ledger = ccr.load_channel_ledger(ccr.channel_ledger_path("sess_test"))
        assert ledger["window"]["n"] == 1
        assert ledger["window"]["transport_errors"] == 0
        assert ledger["window"]["reasons"] == {}, "no client-side double counting"

    def test_guard_pass_emits_envelope_and_no_skip_reason(
        self, ccr_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        big = "structured tool output " * 120
        monkeypatch.setattr(
            "sys.stdin",
            _stdin(json.dumps({"tool_name": "Bash", "tool_response": big, "cwd": "/w/proj"})),
        )
        with (
            patch.object(
                ccr, "post_hook", return_value={"compressed_text": "[compressed: h] tiny"}
            ),
            patch.object(ccr.sys, "stdout", io.StringIO()) as out,
        ):
            assert ccr.main() == 0
            assert "[compressed: h] tiny" in out.getvalue()
        ledger = ccr.load_channel_ledger(ccr.channel_ledger_path("sess_test"))
        assert ledger["window"]["n"] == 1
        assert ledger["window"]["reasons"] == {}

    def test_signal_sent_on_threshold_resets_window(
        self, ccr_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VESMA_CODEMODE_SIGNAL_EVERY_CALLS", "1")
        with (
            patch.object(ccr, "post_hook", return_value={}),
            patch.object(ccr, "post_signal", return_value=(202, '{"accepted": 1}')) as sig,
            patch.object(ccr.sys, "stdout", io.StringIO()),
        ):
            assert ccr.main() == 0
            assert sig.call_count == 1
        body = sig.call_args.args[1]
        assert body["harness_id"] == "zcode"
        assert body["session"] == "sess_test"
        assert body["seq"] == 1 and body["n"] == 1
        ledger = ccr.load_channel_ledger(ccr.channel_ledger_path("sess_test"))
        assert ledger["signal_seq"] == 1 and ledger["window"]["n"] == 0

    def test_failed_signal_keeps_window_and_retries(
        self, ccr_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VESMA_CODEMODE_SIGNAL_EVERY_CALLS", "1")
        with (
            patch.object(ccr, "post_hook", return_value={}),
            patch.object(ccr, "post_signal", side_effect=OSError("core down")),
        ):
            assert ccr.main() == 0  # fail-open; the window is kept
        ledger = ccr.load_channel_ledger(ccr.channel_ledger_path("sess_test"))
        assert ledger["window"]["n"] == 1 and ledger["signal_seq"] == 0
        with (
            patch.object(ccr, "post_hook", return_value={}),
            patch.object(ccr, "post_signal", return_value=(202, "{}")) as sig,
        ):
            assert ccr.main() == 0  # the retry rides the next call
        assert sig.call_count == 1
        ledger = ccr.load_channel_ledger(ccr.channel_ledger_path("sess_test"))
        assert ledger["signal_seq"] == 1
        log_text = Path(ccr.os.environ["VESMA_CODEMODE_CHANNEL_LOG"]).read_text(encoding="utf-8")
        assert "channel signal failed" in log_text

    def test_blown_deadline_records_nothing(
        self, ccr_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VESMA_POSTTOOLUSE_TIMEOUT_S", "0.05")
        with (
            patch.object(ccr, "post_hook") as post,
            patch.object(ccr.sys, "stdout", io.StringIO()),
        ):
            assert ccr.main() == 0
            assert post.call_count == 0
        # no attempt entered the channel → nothing counted (no false drift)
        assert not ccr.channel_ledger_path("sess_test").exists()

    def test_signal_body_shape_matches_rest_contract(self, ccr_env: None) -> None:
        ledger = ccr.load_channel_ledger(ccr.channel_ledger_path("sess_test"))
        ccr.record_attempt(ledger, "http_5xx")
        body = ccr.build_signal_body(ledger, "sess_test")
        assert body == {
            "harness_id": "zcode",
            "session": "sess_test",
            "seq": 1,
            "since_ts": ledger["window"]["since_ts"],
            "n": 1,
            "transport_errors": 1,
            "reason_counts": {"http_5xx": 1},
        }


# ── full HTTP path: programmable dummy upstream (staging practice) ─────────


class _StubState:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.status = 202
        self.response: dict[str, Any] = {}
        self.lock = threading.Lock()


class _StubServer(ThreadingHTTPServer):
    state: _StubState


class _StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 3

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        with self.server.state.lock:
            self.server.state.requests.append(
                (self.path, {k.lower(): v for k, v in self.headers.items()}, body)
            )
            status, payload = self.server.state.status, self.server.state.response
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # http.server dispatches on exactly these method names (N815 is the
    # framework's shape, not ours).
    do_POST = _handle  # noqa: N815
    do_GET = _handle  # noqa: N815


@contextmanager
def _stub_server(state: _StubState) -> Iterator[str]:
    server = _StubServer(("127.0.0.1", 0), _StubHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class TestFullHttpPath:
    def test_sender_posts_real_http_with_token_and_ledgers(
        self, sender_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token_file = tmp_path / "token"
        token_file.write_text("tok-123\n", encoding="utf-8")
        monkeypatch.setenv("VESMA_AGENT_TOKEN_FILE", str(token_file))
        _write_rollout(
            sender_env,
            [_rollout_line("t1", "r1", completed="2026-12-04T10:00:01.000Z")],
        )
        state = _StubState()
        state.status = 202
        state.response = {"accepted": 1, "deduped": 0}
        with (
            _stub_server(state) as base,
            patch.object(sender, "post_batch", wraps=sender.post_batch),
        ):
            monkeypatch.setenv("VESMA_API_URL", base)
            assert sender.main() == 0
        path, headers, body = state.requests[0]
        assert path == "/signals/turn-usage"
        assert headers["authorization"] == "Bearer tok-123"
        assert body["harness_id"] == "zcode" and body["session"] == "sess_test"
        assert sender.load_ledger(sender.ledger_path("sess_test")) == {"t1"}

    def test_wrapper_full_http_path_returns_envelope(
        self, ccr_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token_file = tmp_path / "token"
        token_file.write_text("tok-456\n", encoding="utf-8")
        monkeypatch.setenv("VESMA_AGENT_TOKEN_FILE", str(token_file))
        # B1.5: a realistic over-the-floor payload — the guard passes and
        # the full HTTP path (token header, stub server) is exercised.
        big = "structured tool output " * 120  # 2,640 chars > 2,048
        monkeypatch.setattr(
            "sys.stdin",
            _stdin(json.dumps({"tool_name": "Bash", "tool_response": big, "cwd": "/w/proj"})),
        )
        state = _StubState()
        state.status = 200
        state.response = {"compressed_text": "[compressed: k] short"}
        with _stub_server(state) as base:
            monkeypatch.setenv("VESMA_API_URL", base)
            with patch.object(ccr.sys, "stdout", io.StringIO()) as out:
                assert ccr.main() == 0
        path, headers, _body = state.requests[0]
        assert path == "/hooks/post_tool_call"
        assert headers["authorization"] == "Bearer tok-456"
        envelope = json.loads(out.getvalue())
        assert envelope["hookSpecificOutput"]["additionalContext"] == "[compressed: k] short"


# ── integration: the REAL app (202 + dedup + shadow coverage) ──────────────


def _settings(tmp: Path) -> Any:
    from vesma.config import Settings

    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        vitals={"enabled": True},
        # B1.5: the real-app integration tests pin the pre-B1.5 compress
        # contracts (the guard legs live in tests/test_codemode_b15_no_gain.py),
        # so the no-gain knobs are disabled in THIS harness.
        hooks={"min_output_chars": 0, "min_reduction_pct": 0.0},
        code_graph={"enabled": True, "auto_index": False},
    )
    settings.resolve_paths()
    return settings


@contextmanager
def _rest(tmp_path: Path) -> Iterator[tuple[TestClient, Any]]:
    """The test_metrics_turn_usage REST pattern: patch the singleton,
    copy the routes, run the lifespan."""
    import vesma.api.main as api_main
    from vesma.manager import MemoryManager

    mgr = MemoryManager(_settings(tmp_path))
    api_main._manager = mgr
    api_main._turn_signal_rate.clear()
    test_app = FastAPI(title="Vesma-B11-Test", version="0.1.0", lifespan=api_main.lifespan)
    for route in api_main.app.routes:
        test_app.routes.append(route)
    try:
        with TestClient(test_app) as client:
            yield client, mgr
    finally:
        api_main._manager = None
        api_main._turn_signal_rate.clear()
        mgr.close()


def _coverage_rows(db_path: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return conn.execute(
            "SELECT turn_id, verdict FROM codemode_coverage ORDER BY ts, rowid"
        ).fetchall()
    finally:
        conn.close()


class TestRealAppIntegration:
    def test_sender_batch_202_replay_dedup_and_coverage(self, tmp_path: Path) -> None:
        turns = sender.build_turns(
            [
                _rollout_line("t1", "r1", completed="2026-12-04T10:00:01.000Z"),
                _rollout_line("t2", "r2", completed="2026-12-04T10:01:01.000Z"),
            ]
        )
        body = {
            "harness_id": sender.HARNESS_ID,
            "session": "sess_test",
            "project": "proj",
            "agent": sender.HARNESS_ID,
            "turns": turns,
        }
        with _rest(tmp_path) as (client, mgr):
            first = client.post("/signals/turn-usage", json=body)
            assert first.status_code == 202, first.text
            assert first.json() == {"accepted": 2, "deduped": 0}
            replay = client.post("/signals/turn-usage", json=body)
            assert replay.status_code == 202
            assert replay.json() == {"accepted": 0, "deduped": 2}  # money plane
            # the shadow coverage rows exist per turn (B2 plane is fed)
            assert mgr._vitals_store is not None
            rows = _coverage_rows(mgr._vitals_store.db_path)
            assert {row[0] for row in rows} == {"t1", "t2"}

    def test_wrapper_body_compression_roundtrip(self, tmp_path: Path) -> None:
        body = {
            "session": "sess_test",
            "project": "proj",
            "agent": ccr.AGENT_ID,
            "tool_name": "Bash",
            "output_text": "line1\nline2\n" * 50,
            "auto_compress": True,
        }
        with _rest(tmp_path) as (client, _mgr):
            resp = client.post("/hooks/post_tool_call", json=body)
            assert resp.status_code == 200, resp.text
            payload = resp.json()
        compressed = payload["compressed_text"]
        assert isinstance(compressed, str) and compressed
        envelope = ccr.build_context_envelope(compressed)
        assert envelope["hookSpecificOutput"]["additionalContext"] == compressed


class TestSenderProjectSlugNormalization:
    """Card 8671e11d leg 2: the workspace basename is LOWERCASED.

    The store's project slugs are lowercase ([a-z0-9_-]); a mixed-case
    basename ("GCW", "AgentsGW") would never match the verb-ledger rows
    keyed by the MCP-args slugs and keep the coverage classifier blind.
    """

    def test_resolve_project_lowercases_basename(self) -> None:
        assert sender.resolve_project({"cwd": "/opt/WORK/Komus/Git/devops/imk"}) == "imk"
        assert sender.resolve_project({"cwd": "/var/home/abyss/LABs/Projects/GCW"}) == "gcw"
        assert (
            sender.resolve_project({"cwd": "/var/home/abyss/LABs/Projects/AgentsGW/"}) == "agentsgw"
        )
        assert sender.resolve_project({}) is None
        assert sender.resolve_project({"cwd": ""}) is None


# ── the compaction probe (card 657b3bd0 PoC, wave N4) ────────────────────────


compact_probe = _load_module("vesma-sessionstart-compact.py", "n4_sessionstart_compact_probe")


class TestSessionStartCompactProbe:
    """The PoC probe pins: source-gating (compact only), the ledger row
    shape (key NAMES + safe ids + transcript metadata, never payload
    VALUES), and the fail-open contract."""

    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        payload: dict[str, Any],
        ledger_dir: Path,
        stdin_text: str | None = None,
    ) -> int:
        monkeypatch.setenv("VESMA_COMPACTION_PROBE_LEDGER_DIR", str(ledger_dir))
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin_text or json.dumps(payload)))
        return compact_probe.main()

    def test_compact_source_writes_one_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text('{"role": "user"}\n', encoding="utf-8")
        payload = {
            "hook_event_name": "SessionStart",
            "source": "compact",
            "session_id": "sess-abc",
            "cwd": str(tmp_path),
            "transcript_path": str(transcript),
            "secret_value": "AKIAIOSFODNN7EXAMPLE",
        }
        ledger = tmp_path / "ledger"
        rc = self._run(monkeypatch, payload, ledger)
        assert rc == 0
        rows = (compact_probe.ledger_path()).read_text(encoding="utf-8").splitlines()
        assert len(rows) == 1
        row = json.loads(rows[0])
        assert row["event"] == "sessionstart-compact"
        assert row["source"] == "compact"
        assert row["session_id"] == "sess-abc"
        assert "secret_value" in row["payload_keys"]  # the NAME rides
        assert "AKIAIOSFODNN7EXAMPLE" not in rows[0]  # the VALUE never does
        assert row["transcript"]["exists"] is True
        assert row["transcript"]["bytes"] > 0

    def test_plain_session_start_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = tmp_path / "ledger"
        payload = {"hook_event_name": "SessionStart", "source": "startup"}
        rc = self._run(monkeypatch, payload, ledger)
        assert rc == 0
        assert not compact_probe.ledger_path().exists()

    def test_broken_stdin_fails_open(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ledger = tmp_path / "ledger"
        rc = self._run(monkeypatch, {}, ledger, stdin_text="not-json-at-all")
        assert rc == 0  # fail-open
        # a broken payload has no compact source — nothing written
        assert not compact_probe.ledger_path().exists()

    def test_transcript_absent_is_recorded_honestly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        payload = {"source": "compact", "session_id": "s1"}
        ledger = tmp_path / "ledger"
        self._run(monkeypatch, payload, ledger)
        row = json.loads(compact_probe.ledger_path().read_text(encoding="utf-8").splitlines()[0])
        assert row["transcript"] == {"path_present": False}
