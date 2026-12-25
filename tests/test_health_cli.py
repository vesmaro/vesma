"""Wave 5a3651de — the `vesma health` CLI surface (pins).

Covers the command contract over the live Typer tree:

* `vesma health` (bare) and `vesma health check` — the same pass;
* text report + summary line; `--json` prints the pinned
  vesma.health.v1 payload INSTEAD of text (pure stdout);
* exit codes: 0 no FAIL, 1 at least one FAIL, 2 config/usage error
  (unknown --probe id, disabled surface, invalid config);
* `--snapshot` writes ONE memory card tagged `health-check` through the
  manager (forced per run);
* the runner seam is monkeypatched for the report-shape pins — the
  probe semantics live in test_health_probes.py, the pass-through
  wiring is what is pinned here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vesma.cli._manager import reset_manager
from vesma.cli.main import app
from vesma.health.protocol import HealthReport, ProbeResult, ProbeStatus

runner = CliRunner()


def _result(
    probe_id: str,
    status: ProbeStatus,
    *,
    detail: str = "one line",
    metrics: dict[str, int | float | str] | None = None,
) -> ProbeResult:
    return ProbeResult(
        probe_id=probe_id,
        surface="memory",
        status=status,
        latency_ms=1.5,
        metrics=metrics or {},
        detail=detail,
    )


def _report(statuses: list[ProbeStatus]) -> HealthReport:
    ids = [
        "store_roundtrip",
        "compress_retrieve",
        "assemble_usage",
        "graph_status",
        "recall_recency",
        "transport",
        "hooks_wiring",
    ]
    return HealthReport(
        started_at="2026-12-11T09:00:00+00:00",
        duration_ms=12.0,
        results=tuple(
            _result(ids[i], status, metrics={"k": 1}) for i, status in enumerate(statuses)
        ),
    )


@pytest.fixture
def patched_runner(monkeypatch: pytest.MonkeyPatch):
    """Patch the health_cmd runner seam; the fixture exposes:

    * ``set(report)`` — install a fake runner answering ``report``;
    * ``calls`` — the kwargs of the last fake ``run_probes`` call.
    """
    import vesma.cli.health_cmd as cmd

    state: dict[str, object] = {"calls": {}}

    def _set(report: HealthReport) -> None:
        def fake_run_probes(_settings: object, **kwargs: object) -> HealthReport:
            state["calls"] = dict(kwargs)
            return report

        monkeypatch.setattr(cmd, "run_probes", fake_run_probes)

    state["set"] = _set
    yield state
    reset_manager()


# ── help / registration ───────────────────────────────────────────────────────


@pytest.mark.parametrize("argv", [["health"], ["health", "check"]])
@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_exits_zero(argv: list[str], flag: str) -> None:
    result = runner.invoke(app, [*argv, flag])
    assert result.exit_code == 0
    assert "Usage:" in result.output


def test_bare_health_equals_check(patched_runner) -> None:
    patched_runner["set"](_report([ProbeStatus.OK]))
    bare = runner.invoke(app, ["health"])
    via_sub = runner.invoke(app, ["health", "check"])
    assert bare.exit_code == via_sub.exit_code == 0
    # The only legitimate difference: the per-run history id
    # (hc-<stamp>-<random>) minted fresh by each invocation.
    import re

    def normalize(text: str) -> str:
        return re.sub(r"hc-[0-9TZ]+-[0-9a-f]{8}", "hc-<run-id>", text)

    assert normalize(bare.output) == normalize(via_sub.output)


# ── output shapes ─────────────────────────────────────────────────────────────


def test_text_report_with_summary(patched_runner) -> None:
    patched_runner["set"](_report([ProbeStatus.OK, ProbeStatus.WARN]))
    result = runner.invoke(app, ["health", "check"])
    assert result.exit_code == 0
    assert "store_roundtrip" in result.output
    assert "summary: ok=1 warn=1 fail=0 skip=0" in result.output


def test_json_payload_replaces_text_and_is_pure(patched_runner) -> None:
    patched_runner["set"](_report([ProbeStatus.OK, ProbeStatus.SKIP]))
    result = runner.invoke(app, ["health", "check", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert list(payload) == [
        "schema",
        "started_at",
        "duration_ms",
        "results",
        "summary",
        "exit_code",
    ]
    assert payload["schema"] == "vesma.health.v1"
    assert payload["exit_code"] == 0
    assert payload["summary"] == {"ok": 1, "warn": 0, "fail": 0, "skip": 1}


def _fail_legs_report() -> HealthReport:
    """A report shaped like the compress_retrieve FAIL the QA sweep saw
    (legs list riding the detail) plus one OK row."""
    return HealthReport(
        started_at="2026-12-11T09:00:00+00:00",
        duration_ms=12.0,
        results=(
            _result(
                "compress_retrieve",
                ProbeStatus.FAIL,
                detail="failed legs: roundtrip",
                metrics={"roundtrip_ok": 0, "negatives_ok": 1},
            ),
            _result("store_roundtrip", ProbeStatus.OK, metrics={"hits": 1}),
        ),
    )


def test_json_probe_rows_carry_name_verdict_latency_details(
    patched_runner,
) -> None:
    """QA UX-9 (2026-12-25) pin: `health check --json` is the machine
    surface — every probe row carries the probe name, the verdict, a
    numeric latency and the details (metrics dict + detail text; failed
    LEGS surface in the detail, so scripting/CI gets the root cause)."""
    patched_runner["set"](_fail_legs_report())
    result = runner.invoke(app, ["health", "check", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    rows = {row["probe_id"]: row for row in payload["results"]}
    fail_row = rows["compress_retrieve"]
    assert fail_row["status"] == "fail"
    assert isinstance(fail_row["latency_ms"], (int, float))
    assert fail_row["metrics"] == {"roundtrip_ok": 0, "negatives_ok": 1}
    assert "failed legs: roundtrip" in fail_row["detail"]
    ok_row = rows["store_roundtrip"]
    assert ok_row["status"] == "ok"
    assert ok_row["latency_ms"] == 1.5
    assert ok_row["detail"] == "one line"


def test_exit_code_one_on_fail(patched_runner) -> None:
    patched_runner["set"](_report([ProbeStatus.OK, ProbeStatus.FAIL]))
    result = runner.invoke(app, ["health", "check"])
    assert result.exit_code == 1

    result_json = runner.invoke(app, ["health", "check", "--json"])
    assert json.loads(result_json.output)["exit_code"] == 1


# ── usage errors (exit 2) ─────────────────────────────────────────────────────


def test_unknown_probe_id_exits_two(patched_runner) -> None:
    result = runner.invoke(app, ["health", "check", "--probe", "bogus_probe"])
    assert result.exit_code == 2
    assert "bogus_probe" in result.output + str(result.stderr_bytes or b"")


def test_known_probe_id_accepted(patched_runner) -> None:
    patched_runner["set"](_report([ProbeStatus.OK]))
    result = runner.invoke(app, ["health", "check", "--probe", "store_roundtrip"])
    assert result.exit_code == 0


def test_disabled_surface_exits_two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reset_manager()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
        "health_check:\n"
        "  enabled: false\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    try:
        result = runner.invoke(app, ["health", "check"])
        assert result.exit_code == 2
    finally:
        reset_manager()


def test_invalid_config_exits_two_not_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_manager()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
        "health_check:\n"
        "  probes:\n"
        "    typo_probe: false\n"  # unknown probe id — loud config error
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    try:
        result = runner.invoke(app, ["health", "check"])
        assert result.exit_code == 2
        assert "Traceback" not in (result.output or "")
    finally:
        reset_manager()


# ── snapshot ──────────────────────────────────────────────────────────────────


def test_snapshot_writes_one_health_check_card(
    patched_runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--snapshot forces ONE memory card; the store row carries the tags."""
    patched_runner["set"](_report([ProbeStatus.OK, ProbeStatus.FAIL]))
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    try:
        result = runner.invoke(app, ["health", "check", "--snapshot"])
        assert result.exit_code == 1  # the FAIL in the synthetic report
        assert "snapshot written" in result.output

        from vesma.cli._manager import get_manager

        mgr = get_manager(str(cfg))
        hits = mgr.search("health-check snapshot", tags=["health-check"], include_raw=True)
        assert len(hits) == 1
        card = hits[0].memory
        assert "vesma:checkpoint" in card.tags
        assert "counts: ok=1 warn=0 fail=1 skip=0" in card.content
        # The attention section names the failing probe, not the OK one.
        assert "compress_retrieve [fail]" in card.content
        assert "store_roundtrip [fail]" not in card.content
    finally:
        reset_manager()


# ── deep flag pass-through ────────────────────────────────────────────────────


def test_deep_flag_reaches_the_runner(patched_runner) -> None:
    patched_runner["set"](_report([ProbeStatus.OK]))
    default = runner.invoke(app, ["health", "check"])
    deep = runner.invoke(app, ["health", "check", "--deep"])
    assert default.exit_code == deep.exit_code == 0
    calls: dict[str, object] = patched_runner["calls"]  # type: ignore[assignment]
    assert calls.get("deep") is True


# ── history wiring (Leg B's store plane, called from the CLI layer) ──────────


@pytest.fixture
def persist_spy(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Capture persist_health_report calls (the CLI's lazy import resolves
    the module attribute at call time, so patching the module works)."""
    import vesma.health.store as store_mod

    calls: list[dict[str, object]] = []

    def fake_persist(store: object, report: object, **kwargs: object) -> str:
        calls.append({"store": store, "report": report, **kwargs})
        return "hc-fake-run-id"

    monkeypatch.setattr(store_mod, "persist_health_report", fake_persist)
    return calls


def test_history_persisted_by_default(patched_runner, persist_spy) -> None:
    patched_runner["set"](_report([ProbeStatus.OK]))
    result = runner.invoke(app, ["health", "check"])
    assert result.exit_code == 0
    assert len(persist_spy) == 1
    assert "history persisted: hc-fake-run-id" in result.output


def test_no_store_suppresses_history_for_this_run(patched_runner, persist_spy) -> None:
    patched_runner["set"](_report([ProbeStatus.OK]))
    result = runner.invoke(app, ["health", "check", "--no-store"])
    assert result.exit_code == 0
    assert persist_spy == []
    assert "history persisted" not in result.output


def test_history_config_master_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """store_history=false in the config: even --store stays off (the
    config section is the master; the flag only suppresses per run)."""
    import vesma.health.store as store_mod

    calls: list[object] = []

    def fake_persist(*_a: object, **_k: object) -> str:
        calls.append("persisted")
        return "hc-fake-run-id"

    monkeypatch.setattr(store_mod, "persist_health_report", fake_persist)
    reset_manager()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
        "health_check:\n"
        "  store_history: false\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    try:
        result = runner.invoke(app, ["health", "check", "--store"])
        assert result.exit_code == 0
        assert calls == []
        assert "history persisted" not in result.output
    finally:
        reset_manager()


def test_persist_failure_is_non_fatal(
    patched_runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raising persist_health_report never breaks the check: the report
    still renders, exit code unchanged, ONE honest stderr line (never a
    traceback)."""
    import vesma.health.store as store_mod

    def raising_persist(*_a: object, **_k: object) -> str:
        raise RuntimeError("synthetic sidecar crash")

    monkeypatch.setattr(store_mod, "persist_health_report", raising_persist)
    reset_manager()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    try:
        result = runner.invoke(app, ["health", "check"])
        assert result.exit_code == 0
        assert "store_roundtrip" in result.output  # the report rendered
        assert "Traceback" not in result.output
        assert "history persist failed" in result.stderr
    finally:
        reset_manager()


def test_vitals_disabled_store_run_is_honest(
    patched_runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vitals.enabled=false with the store leg on: no sidecar exists —
    one honest stderr line, exit 0, report intact."""
    patched_runner["set"](_report([ProbeStatus.OK]))
    reset_manager()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
        "vitals:\n"
        "  enabled: false\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    try:
        result = runner.invoke(app, ["health", "check"])
        assert result.exit_code == 0
        assert "store_roundtrip" in result.output
        assert "history plane unavailable" in result.stderr
    finally:
        reset_manager()


def test_probe_ids_reach_the_runner_in_order(patched_runner) -> None:
    """--probe (repeatable) passes the id list through, order preserved."""
    patched_runner["set"](_report([ProbeStatus.OK]))
    result = runner.invoke(
        app,
        [
            "health",
            "check",
            "--no-store",  # hermetic: the pass-through is what is pinned
            "--probe",
            "transport",
            "--probe",
            "store_roundtrip",
        ],
    )
    assert result.exit_code == 0
    calls: dict[str, object] = patched_runner["calls"]  # type: ignore[assignment]
    assert calls.get("probe_ids") == ["transport", "store_roundtrip"]

    runner.invoke(
        app,
        [
            "health",
            "check",
            "--no-store",
            "--probe",
            "hooks_wiring",
            "--probe",
            "transport",
        ],
    )
    assert patched_runner["calls"].get("probe_ids") == [  # type: ignore[union-attr]
        "hooks_wiring",
        "transport",
    ]


def test_all_toggled_off_bare_check_is_honest(patched_runner) -> None:
    """A report with ZERO results never prints the green success line:
    the honest 'no probes ran' note rides stderr instead."""
    patched_runner["set"](_report([]))
    result = runner.invoke(app, ["health", "check", "--no-store"])
    assert result.exit_code == 0
    assert "All probes passed" not in result.output
    assert "no probes ran" in result.stderr


def test_all_skip_report_is_not_a_green_pass(patched_runner) -> None:
    """A NON-empty report where every probe answered SKIP (an explicit
    selection fully toggled off) still exits 0, but the green "All
    probes passed" line is replaced by the honest all-skipped note."""
    patched_runner["set"](_report([ProbeStatus.SKIP]))
    result = runner.invoke(app, ["health", "check", "--no-store"])
    assert result.exit_code == 0
    assert "All probes passed" not in result.output
    assert "no FAIL — all probes skipped (not run on this installation)" in result.output


def test_snapshot_config_default_writes_the_card(
    patched_runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """health_check.snapshot_to_memory=true in the config triggers the
    snapshot leg without the --snapshot flag."""
    patched_runner["set"](_report([ProbeStatus.OK]))
    reset_manager()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
        "health_check:\n"
        "  snapshot_to_memory: true\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    try:
        result = runner.invoke(app, ["health", "check"])
        assert result.exit_code == 0
        assert "snapshot written" in result.output

        from vesma.cli._manager import get_manager

        mgr = get_manager(str(cfg))
        hits = mgr.search("health-check snapshot", tags=["health-check"], include_raw=True)
        assert len(hits) == 1
    finally:
        reset_manager()


def test_snapshot_failure_is_non_fatal(
    patched_runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raising write_snapshot never replaces the report with a
    traceback: the report renders, exit code is the report's, ONE stderr
    line names the failure."""
    import vesma.cli.health_cmd as cmd

    def raising_snapshot(*_a: object, **_k: object) -> str:
        raise RuntimeError("synthetic card crash")

    monkeypatch.setattr(cmd, "write_snapshot", raising_snapshot)
    patched_runner["set"](_report([ProbeStatus.OK]))
    reset_manager()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    try:
        result = runner.invoke(app, ["health", "check", "--snapshot"])
        assert result.exit_code == 0  # a failed snapshot is NOT a probe FAIL
        assert "store_roundtrip" in result.output
        assert "Traceback" not in result.output
        assert "snapshot write failed" in result.stderr
    finally:
        reset_manager()


def test_options_before_subcommand_print_the_note(patched_runner) -> None:
    """`vesma health --json check`: the options would be silently
    dropped — the callback prints the stderr note, the subcommand then
    runs with its own defaults."""
    patched_runner["set"](_report([ProbeStatus.OK]))
    result = runner.invoke(app, ["health", "--json", "check"])
    assert result.exit_code == 0
    assert "options placed before the subcommand are ignored" in result.stderr


def test_json_snapshot_notice_lands_on_stderr_only(
    patched_runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JSON mode: the snapshot notice rides stderr — stdout stays the
    pure pinned payload."""
    patched_runner["set"](_report([ProbeStatus.OK]))
    reset_manager()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    try:
        result = runner.invoke(app, ["health", "check", "--json", "--snapshot"])
        assert result.exit_code == 0
        payload = json.loads(result.stdout)  # stdout parses ALONE — pure payload
        assert payload["schema"] == "vesma.health.v1"
        assert "snapshot written" in result.stderr
    finally:
        reset_manager()


def test_history_and_snapshot_carry_the_same_run_id(
    patched_runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--store --snapshot over the REAL store+snapshot legs (the runner
    seam patched for hermeticity): the sidecar rows and the card content
    ride ONE run id (the A4 one-identity-per-run contract)."""
    import re

    from vesma.cli._manager import get_manager
    from vesma.config import load_settings
    from vesma.metrics.boundary import create_vitals_store

    patched_runner["set"](_report([ProbeStatus.OK, ProbeStatus.WARN]))
    reset_manager()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    try:
        result = runner.invoke(app, ["health", "check", "--snapshot"])
        assert result.exit_code == 0

        settings = load_settings(str(cfg))
        sidecar = create_vitals_store(settings)
        assert sidecar is not None
        rows = sidecar.health_check_history()
        assert rows, "history rows must exist on a --store run"

        mgr = get_manager(str(cfg))
        hits = mgr.search("health-check snapshot", tags=["health-check"], include_raw=True)
        assert len(hits) == 1
        card_run = re.search(r"\(run (hc-\S+?)\)", hits[0].memory.content)
        assert card_run is not None, "the card must name its run id"
        card_run_id = card_run.group(1)
        assert {r["run_id"] for r in rows} == {card_run_id}
    finally:
        reset_manager()


# ── trends: the Leg B renderer wired at the CLI ──────────────────────────────


def _trends_env(tmp_path: Path, *, vitals_disabled: bool = False) -> Path:
    """A tmp config for the trends command (the history plane follows the
    vitals sidecar; `vitals.enabled=false` removes it entirely)."""
    cfg = tmp_path / "config.yaml"
    body = (
        "vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        "  db_name: t.db\n"
    )
    if vitals_disabled:
        body += "vitals:\n  enabled: false\n"
    cfg.write_text(body)
    return cfg


def _seed_history(cfg: Path, runs: int) -> int:
    """Persist `runs` full reports into the config's own vitals sidecar;
    returns the expected row count."""
    from vesma.config import load_settings
    from vesma.health.store import persist_health_report
    from vesma.metrics.boundary import create_vitals_store

    settings = load_settings(str(cfg))
    sidecar = create_vitals_store(settings)
    assert sidecar is not None, "the tmp config must enable the vitals plane"
    for i in range(runs):
        persist_health_report(sidecar, _report([ProbeStatus.OK] * 7), run_id=f"hc-seed{i}")
    return runs * len(_report([ProbeStatus.OK] * 7).results)


def test_trends_html_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--out` produces the self-contained offline HTML and prints its path."""
    cfg = _trends_env(tmp_path)
    assert _seed_history(cfg, runs=2) > 0
    out = tmp_path / "trends.html"
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    result = runner.invoke(app, ["health", "trends", "--out", str(out)])
    assert result.exit_code == 0
    assert out.exists()
    assert "<title>vesma health trends</title>" in out.read_text(encoding="utf-8")
    assert "trends report written:" in result.output


def test_trends_text_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without --out the text table goes to stdout."""
    cfg = _trends_env(tmp_path)
    _seed_history(cfg, runs=1)
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    result = runner.invoke(app, ["health", "trends"])
    assert result.exit_code == 0
    assert "vesma health trends" in result.output
    assert "rows (newest first)" in result.output


def test_trends_last_limits_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--last N` bounds the rendered window (3 runs x 7 probes = 21 rows)."""
    cfg = _trends_env(tmp_path)
    _seed_history(cfg, runs=3)
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    result = runner.invoke(app, ["health", "trends", "--last", "8"])
    assert result.exit_code == 0
    assert "8 rows (newest first)" in result.output


def test_trends_empty_history_honest_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty history: honest one-line notice, exit 0 (not a failure)."""
    cfg = _trends_env(tmp_path)
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    result = runner.invoke(app, ["health", "trends"])
    assert result.exit_code == 0
    combined = result.output + str(result.stderr_bytes or b"", encoding="utf-8")
    assert "no health runs recorded" in combined


def test_trends_vitals_disabled_honest_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vitals.enabled=false: no sidecar exists — honest notice, exit 0."""
    cfg = _trends_env(tmp_path, vitals_disabled=True)
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    result = runner.invoke(app, ["health", "trends"])
    assert result.exit_code == 0
    combined = result.output + str(result.stderr_bytes or b"", encoding="utf-8")
    assert "history plane unavailable" in combined
