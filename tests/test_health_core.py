"""Wave 5a3651de core — health types, registry, renderers, config, runner.

Covers the shared contract the brief pins:

* ``protocol`` — ProbeStatus/ProbeResult/HealthReport shapes and the
  four-key summary (pinned key set);
* ``registry`` — the ordered 7-probe registry, id uniqueness, the
  registry↔implementation consistency, loud unknown-id validation;
* ``report`` — the pinned ``vesma.health.v1`` JSON schema (exact key
  set and key order), the plain-text table, the 0/1 exit contract;
* ``config`` — HealthCheckConfig defaults, ``gt=0`` timeout, unknown
  probe-id refusal at validation time, root Settings wiring, env
  override;
* ``runner`` — probe exception → FAIL, timeout → FAIL, ``probe_ids``
  filtering in registry order, per-probe config toggles (a toggled-off
  probe is ABSENT, not SKIP), the never-raises-out guarantee.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from vesma.config import HealthCheckConfig, Settings
from vesma.health import (
    HEALTH_SCHEMA_VERSION,
    PROBE_FUNCS,
    PROBE_IDS,
    PROBES,
    HealthReport,
    ProbeResult,
    ProbeStatus,
    get_probe_spec,
    render_json,
    render_text,
    report_exit_code,
    validate_probe_ids,
)
from vesma.health import runner as runner_mod

# ── protocol ──────────────────────────────────────────────────────────────────


class TestProtocol:
    def test_status_vocabulary_is_pinned(self) -> None:
        assert {s.value for s in ProbeStatus} == {"ok", "warn", "fail", "skip"}

    def test_summary_counts_and_exact_keys(self) -> None:
        report = HealthReport(
            started_at="2026-12-11T00:00:00+00:00",
            duration_ms=1.0,
            results=(
                _res("a", ProbeStatus.OK),
                _res("b", ProbeStatus.WARN),
                _res("c", ProbeStatus.FAIL),
                _res("d", ProbeStatus.SKIP),
                _res("e", ProbeStatus.OK),
            ),
        )
        assert report.summary == {"ok": 2, "warn": 1, "fail": 1, "skip": 1}
        assert list(report.summary) == ["ok", "warn", "fail", "skip"]

    def test_result_is_frozen_and_json_safe_metrics(self) -> None:
        r = _res("a", ProbeStatus.OK, metrics={"n": 1, "x": 0.5, "s": "v"})
        with pytest.raises(Exception):  # noqa: B017 — frozen dataclass affinity
            r.status = ProbeStatus.FAIL  # type: ignore[misc]
        # int/float/str values serialize cleanly.
        assert json.dumps(r.metrics) == '{"n": 1, "x": 0.5, "s": "v"}'


def _res(
    probe_id: str, status: ProbeStatus, *, metrics: dict[str, int | float | str] | None = None
) -> ProbeResult:
    return ProbeResult(
        probe_id=probe_id,
        surface="memory",
        status=status,
        latency_ms=1.0,
        metrics=metrics or {},
        detail="one line",
    )


# ── registry ──────────────────────────────────────────────────────────────────


class TestRegistry:
    def test_seven_probes_in_pinned_order(self) -> None:
        assert [s.id for s in PROBES] == [
            "store_roundtrip",
            "compress_retrieve",
            "assemble_usage",
            "graph_status",
            "recall_recency",
            "transport",
            "hooks_wiring",
        ]

    def test_ids_unique_and_surfaces_named(self) -> None:
        assert len(PROBE_IDS) == len(PROBES)
        for spec in PROBES:
            assert spec.surface, f"{spec.id} carries no surface"
            assert spec.description, f"{spec.id} carries no description"

    def test_every_registry_entry_has_exactly_one_implementation(self) -> None:
        assert set(PROBE_FUNCS) == PROBE_IDS, (
            "PROBES registry and PROBE_FUNCS implementations drifted"
        )

    def test_get_probe_spec_roundtrip(self) -> None:
        spec = get_probe_spec("compress_retrieve")
        assert spec is not None and spec.surface == "ccr"
        assert get_probe_spec("nope") is None

    def test_unknown_ids_refused_loudly(self) -> None:
        with pytest.raises(ValueError, match="bogus_probe"):
            validate_probe_ids(["store_roundtrip", "bogus_probe"])

    def test_every_probe_declares_headline_metrics(self) -> None:
        """The registry is the single point of truth for the renderers'
        headline metric (report text column + snapshot card): every spec
        carries a non-empty ordered preference of identifier keys."""
        for spec in PROBES:
            assert spec.key_metrics, f"{spec.id} declares no key_metrics"
            for key in spec.key_metrics:
                assert key.isidentifier(), f"{spec.id}: bad key metric {key!r}"


# ── report ────────────────────────────────────────────────────────────────────


class TestReport:
    def _report(self) -> HealthReport:
        return HealthReport(
            started_at="2026-12-11T09:00:00+00:00",
            duration_ms=42.5,
            results=(
                _res("store_roundtrip", ProbeStatus.OK, metrics={"chars_written": 100}),
                _res("compress_retrieve", ProbeStatus.OK, metrics={"reduction_pct": 90.0}),
                _res("graph_status", ProbeStatus.WARN, metrics={"fresh_pct": 12.5}),
                _res("transport", ProbeStatus.SKIP),
            ),
        )

    def test_json_schema_exact_key_set_and_order(self) -> None:
        payload = json.loads(render_json(self._report()))
        assert list(payload) == [
            "schema",
            "started_at",
            "duration_ms",
            "results",
            "summary",
            "exit_code",
        ]
        assert payload["schema"] == HEALTH_SCHEMA_VERSION == "vesma.health.v1"
        assert list(payload["results"][0]) == [
            "probe_id",
            "surface",
            "status",
            "latency_ms",
            "metrics",
            "detail",
        ]
        assert payload["summary"] == {"ok": 2, "warn": 1, "fail": 0, "skip": 1}
        assert payload["exit_code"] == 0

    def test_json_is_stable_across_calls(self) -> None:
        assert render_json(self._report()) == render_json(self._report())

    def test_exit_code_fail_vs_clean(self) -> None:
        assert report_exit_code(self._report()) == 0  # WARN/SKIP allowed
        failing = HealthReport(
            started_at="x",
            duration_ms=1.0,
            results=(_res("a", ProbeStatus.OK), _res("b", ProbeStatus.FAIL)),
        )
        assert report_exit_code(failing) == 1

    def test_text_table_one_row_per_probe_plus_summary(self) -> None:
        text = render_text(self._report())
        assert text.splitlines()[0].startswith("PROBE")
        for probe_id in ("store_roundtrip", "compress_retrieve", "graph_status", "transport"):
            assert probe_id in text
        assert "summary: ok=2 warn=1 fail=0 skip=1" in text

    def test_text_marks_carry_status_column(self) -> None:
        text = render_text(self._report())
        # The fixed-width status column holds the mark; SKIP/WARN rows
        # render their mark, and no row renders a FAIL mark here.
        assert "WARN" in text
        assert "SKIP" in text
        assert not any(
            line[33:37] == "FAIL"
            for line in text.splitlines()  # status column slice
        )

    def test_fail_detail_backslash_bracket_renders_through_markup_console(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Wave-3 residual: a crash message carrying ``\\[...]`` must
        survive the markup-enabled Console print of the text table.

        rich counts PRECEDING BACKSLASHES in ``_parse``: an even count
        yields a literal ``\\`` PLUS a live tag, so the hand-rolled
        ``replace("[", "\\[")`` turned an odd raw count even — a
        closing-tag shape raised MarkupError mid-report, an open-tag
        shape swallowed the bracket text. The official escape doubles
        the backslashes and keeps everything literal."""
        settings = _runner_settings(tmp_path, probes={"store_roundtrip": True})

        def boom(*_a: object, **_k: object) -> None:
            raise RuntimeError("path ended at \\[x]")

        monkeypatch.setitem(PROBE_FUNCS, "store_roundtrip", boom)
        report = runner_mod.run_probes(settings, probe_ids=["store_roundtrip"])
        assert report.results[0].status is ProbeStatus.FAIL
        text = render_text(report)
        out = io.StringIO()
        Console(file=out, width=200, markup=True).print(text)  # as health_cmd prints
        assert "path ended at \\[x]" in out.getvalue()

    def test_key_metric_str_cell_is_markup_escaped(self) -> None:
        """Wave-3 residual (latent): str metric values are probe-
        controlled — the KEY METRIC cell gets the same official escape
        as the DETAIL cell."""
        report = HealthReport(
            started_at="x",
            duration_ms=1.0,
            results=(_res("a", ProbeStatus.OK, metrics={"note": "[x] odd"}),),
        )
        text = render_text(report)
        assert "note=\\[x] odd" in text  # escaped form pre-staged for the Console
        out = io.StringIO()
        Console(file=out, width=200, markup=True).print(text)
        assert "note=[x] odd" in out.getvalue()  # renders as literal text


# ── config ────────────────────────────────────────────────────────────────────


class TestConfig:
    def test_defaults_match_the_brief(self) -> None:
        cfg = HealthCheckConfig()
        assert cfg.enabled is True
        assert cfg.store_history is True
        assert cfg.snapshot_to_memory is False
        assert cfg.snapshot_project == "vesma"
        assert cfg.timeout_s == 10.0
        assert cfg.probes == {}

    def test_timeout_must_be_positive(self) -> None:
        with pytest.raises(Exception):  # noqa: B017 — pydantic ValidationError
            HealthCheckConfig(timeout_s=0)

    def test_unknown_probe_id_is_a_loud_config_error(self) -> None:
        with pytest.raises(Exception, match="bogus"):
            HealthCheckConfig(probes={"bogus": False})

    def test_known_probe_ids_accepted(self) -> None:
        cfg = HealthCheckConfig(probes={"store_roundtrip": False, "transport": True})
        assert cfg.probes == {"store_roundtrip": False, "transport": True}

    def test_wired_into_root_settings(self) -> None:
        settings = Settings()
        assert settings.health_check.snapshot_project == "vesma"
        assert settings.health_check.timeout_s > 0

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VESMA_HEALTH_CHECK__TIMEOUT_S", "2.5")
        monkeypatch.setenv("VESMA_HEALTH_CHECK__SNAPSHOT_TO_MEMORY", "true")
        settings = Settings()
        assert settings.health_check.timeout_s == 2.5
        assert settings.health_check.snapshot_to_memory is True


# ── runner ────────────────────────────────────────────────────────────────────


def _runner_settings(tmp_path: Path, **cfg_over: object) -> Settings:
    kwargs: dict[str, object] = {
        "vesma": {
            "vault_path": str(tmp_path / "vault"),
            "data_dir": str(tmp_path / "data"),
            "db_name": "t.db",
        },
        "scanner": {"enabled": False},
    }
    if cfg_over:
        kwargs["health_check"] = cfg_over
    settings = Settings(**kwargs)  # type: ignore[arg-type]
    settings.resolve_paths()
    return settings


class _FakeMgr:
    """Bare manager stand-in — runner semantics tests never touch a store.

    Carries a real (default, pathless-resolved) ``settings`` because the
    read-only probes read the config sections; no storage is touched.
    """

    def __init__(self) -> None:
        self.settings = Settings()

    def close(self) -> None:
        pass


class TestRunner:
    def test_probe_exception_becomes_fail_never_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _runner_settings(tmp_path, probes={"store_roundtrip": True})

        def boom(*_a: object, **_k: object) -> None:
            raise RuntimeError("synthetic probe crash")

        monkeypatch.setitem(PROBE_FUNCS, "store_roundtrip", boom)
        report = runner_mod.run_probes(settings, probe_ids=["store_roundtrip"])
        assert len(report.results) == 1
        r = report.results[0]
        assert r.status is ProbeStatus.FAIL
        assert "synthetic probe crash" in r.detail

    def test_timeout_becomes_fail(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import time as time_mod

        settings = _runner_settings(tmp_path, timeout_s=0.2)

        def sleeper(*_a: object, **_k: object) -> None:
            time_mod.sleep(1.0)

        monkeypatch.setitem(PROBE_FUNCS, "store_roundtrip", sleeper)
        report = runner_mod.run_probes(settings, probe_ids=["store_roundtrip"])
        r = report.results[0]
        assert r.status is ProbeStatus.FAIL
        assert "timed out" in r.detail

    def test_probe_ids_filter_keeps_registry_order(self, tmp_path: Path) -> None:
        settings = _runner_settings(tmp_path)
        report = runner_mod.run_probes(
            settings,
            probe_ids=["hooks_wiring", "store_roundtrip"],
            _manager=_FakeMgr(),  # type: ignore[arg-type]
        )
        assert [r.probe_id for r in report.results] == ["store_roundtrip", "hooks_wiring"]

    def test_config_toggle_removes_probe_from_implicit_run(self, tmp_path: Path) -> None:
        """Full-registry run: a toggled-off probe is ABSENT (it did not
        run — it is not a SKIP)."""
        settings = _runner_settings(tmp_path, probes={"store_roundtrip": False})
        report = runner_mod.run_probes(settings, _manager=_FakeMgr())  # type: ignore[arg-type]
        ids = [r.probe_id for r in report.results]
        assert "store_roundtrip" not in ids
        assert set(ids) == {s.id for s in PROBES} - {"store_roundtrip"}

    def test_explicit_but_disabled_probe_is_an_honest_skip_row(self, tmp_path: Path) -> None:
        """--probe under a config toggle: the requested-but-disabled probe
        STAYS in the report as a SKIP row (never a silent green pass)."""
        settings = _runner_settings(tmp_path, probes={"transport": False})
        report = runner_mod.run_probes(
            settings,
            probe_ids=["transport", "hooks_wiring"],
            _manager=_FakeMgr(),  # type: ignore[arg-type]
        )
        assert [r.probe_id for r in report.results] == ["transport", "hooks_wiring"]
        skipped = report.results[0]
        assert skipped.status is ProbeStatus.SKIP
        assert skipped.detail == "disabled by health_check.probes toggle"
        assert skipped.latency_ms == 0.0
        assert skipped.metrics == {}

    def test_explicit_selection_all_toggled_off_is_ordered_skip_rows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The explicit-subset boundary: EVERY requested id toggled off →
        each requested id answers as a SKIP row in registry order with
        the exact toggle detail, NO manager is built (nothing runs —
        pinned by counting ``_manager_for`` calls), and the report is
        non-empty (the downstream "no probes ran" honesty never fires)."""
        settings = _runner_settings(tmp_path, probes={s.id: False for s in PROBES})
        calls = {"manager_for": 0}

        def counting_manager_for(_settings: object) -> _FakeMgr:
            calls["manager_for"] += 1
            return _FakeMgr()

        monkeypatch.setattr(runner_mod, "_manager_for", counting_manager_for)
        report = runner_mod.run_probes(
            settings,
            probe_ids=["hooks_wiring", "store_roundtrip", "transport"],
        )
        assert [r.probe_id for r in report.results] == [
            "store_roundtrip",
            "transport",
            "hooks_wiring",
        ]
        assert all(r.status is ProbeStatus.SKIP for r in report.results)
        assert all(r.detail == "disabled by health_check.probes toggle" for r in report.results)
        assert report.summary == {"ok": 0, "warn": 0, "fail": 0, "skip": 3}
        assert calls["manager_for"] == 0

    def test_default_run_covers_registry_in_order(self, tmp_path: Path) -> None:
        """run_probes without probe_ids covers EVERY registry probe, in
        registry order — presence+order is the contract (statuses vary:
        the bare fake manager makes most probes FAIL honestly)."""
        settings = _runner_settings(tmp_path)
        report = runner_mod.run_probes(settings, _manager=_FakeMgr())  # type: ignore[arg-type]
        assert [r.probe_id for r in report.results] == [s.id for s in PROBES]

    def test_own_manager_close_failure_is_swallowed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The runner-built manager failing to close never masks the
        report (the report still comes back, never raises out)."""
        settings = _runner_settings(tmp_path)

        class _BrokenCloseMgr(_FakeMgr):
            def close(self) -> None:
                raise RuntimeError("synthetic close crash")

        monkeypatch.setattr(runner_mod, "_manager_for", lambda _s: _BrokenCloseMgr())
        report = runner_mod.run_probes(settings, probe_ids=["hooks_wiring"])
        assert [r.probe_id for r in report.results] == ["hooks_wiring"]
        assert report.results[0].status is ProbeStatus.OK

    def test_project_tag_defaults_to_config_snapshot_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """project_tag falls back to ``health_check.snapshot_project``.

        A NON-default slug pins the flow-through: asserting against the
        default "vesma" would false-pass a runner hardcoding the same
        literal.
        """
        captured: dict[str, object] = {}

        def fake_probe(_mgr: object, **kwargs: object) -> ProbeResult:
            captured.update(kwargs)
            return ProbeResult(
                probe_id="store_roundtrip",
                surface="memory",
                status=ProbeStatus.OK,
                latency_ms=0.0,
                metrics={},
                detail="fake",
            )

        monkeypatch.setitem(PROBE_FUNCS, "store_roundtrip", fake_probe)
        settings = _runner_settings(tmp_path, snapshot_project="custom")
        runner_mod.run_probes(settings, probe_ids=["store_roundtrip"], _manager=_FakeMgr())  # type: ignore[arg-type]
        assert captured["project_tag"] == settings.health_check.snapshot_project == "custom"

    def test_disabled_surface_yields_empty_report(self, tmp_path: Path) -> None:
        settings = _runner_settings(tmp_path, enabled=False)
        report = runner_mod.run_probes(settings)
        assert report.results == ()
        assert report.summary == {"ok": 0, "warn": 0, "fail": 0, "skip": 0}

    def test_timeout_override_wins_over_config(self, tmp_path: Path) -> None:
        settings = _runner_settings(tmp_path, timeout_s=99.0)
        # The override only changes the bound, not the outcome — pinned
        # by running a real (fast) probe under an explicit 5s bound.
        report = runner_mod.run_probes(
            settings,
            probe_ids=["hooks_wiring"],
            timeout_s=5.0,
            _manager=_FakeMgr(),  # type: ignore[arg-type]
        )
        assert report.results[0].status is ProbeStatus.OK
