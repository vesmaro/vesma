"""Trends HTML renderer (card 5a3651de Leg B) — offline, escaped, self-contained.

Contract under test:

* ``render_trends_html(rows, *, out_path) -> Path`` writes a
  self-contained static page — inline CSS + inline SVG only, ZERO
  network (no scripts, no external refs, no @import); the file must
  render from ``file://`` in an air-gapped browser;
* every dynamic string is HTML-escaped — a hostile probe id/detail/run
  id from the history cannot break out into the markup;
* the four sections exist and stay honest: runs-over-time counts, the
  probe-by-run status strip (green/amber/red/gray + neutral unknown),
  per-probe latency sparklines (polyline; flat series degenerate to a
  marker), and the capped data table;
* rendering is DEFENSIVE: non-numeric ``ts`` rows are skipped, unknown
  statuses get the neutral gray, empty history still yields a valid
  document;
* ``render_trends_text`` — the plain-text stdout fallback.

Self-isolated (tmp dirs).
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from typing import Any

from rich.console import Console

from vesma.health.trends import (
    MAX_TABLE_ROWS,
    MAX_TREND_RUNS,
    render_trends_html,
    render_trends_text,
)

_BASE = 1_760_000_000.0  # 2025-10-09 UTC — a fixed anchor, no flaky "now"


def _row(
    run_id: str = "hc-r1",
    probe_id: str = "store_roundtrip",
    surface: str = "memory",
    status: str = "ok",
    latency_ms: float = 12.5,
    detail: str = "probe finished cleanly",
    metrics: dict[str, Any] | None = None,
    offset_s: float = 0.0,
) -> dict[str, Any]:
    return {
        "ts": _BASE + offset_s,
        "run_id": run_id,
        "probe_id": probe_id,
        "surface": surface,
        "status": status,
        "latency_ms": latency_ms,
        "metrics": metrics if metrics is not None else {"hits": 1},
        "detail": detail,
    }


def _render(tmp_path: Path, rows: list[dict[str, Any]]) -> tuple[Path, str]:
    out = render_trends_html(rows, out_path=tmp_path / "nested" / "trends.html")
    return out, out.read_text(encoding="utf-8")


# ── offline / self-contained ──────────────────────────────────────────────────


def test_html_is_selfcontained_offline(tmp_path: Path) -> None:
    out, html = _render(tmp_path, [_row()])
    assert out == tmp_path / "nested" / "trends.html"
    assert out.parent.is_dir()  # parent dirs created
    assert html.startswith("<!DOCTYPE html>")
    lowered = html.lower()
    # zero network: no scripts, no external fetches of any kind
    assert "<script" not in lowered
    assert "http://" not in lowered
    assert "https://" not in lowered
    assert "<link" not in lowered
    assert "@import" not in lowered
    assert "src=" not in lowered
    assert "href=" not in lowered
    # styles are inline, fonts are not loaded from anywhere
    assert "<style>" in html
    assert "font-family" in html


# ── escaping ──────────────────────────────────────────────────────────────────


def test_dynamic_strings_are_escaped(tmp_path: Path) -> None:
    hostile = _row(
        run_id='hc-x"><img src=x onerror=alert(1)>',
        probe_id="<script>alert('probe')</script>",
        surface="<b>memory</b>",
        detail='<script>steal("cookies")</script> & quotes " ',
    )
    _, html = _render(tmp_path, [hostile])
    assert "<script>alert" not in html  # no raw script breaks through
    assert "<img src=x" not in html
    assert "&lt;script&gt;" in html
    assert "&lt;b&gt;memory&lt;/b&gt;" in html
    assert "&amp;" in html
    # the hostile payloads still SURFACE (escaped) in the data table
    assert "steal" in html


# ── sections ──────────────────────────────────────────────────────────────────


def test_all_four_status_colors_present(tmp_path: Path) -> None:
    rows = [
        _row(probe_id="p_ok", status="ok", offset_s=0),
        _row(probe_id="p_warn", status="warn", offset_s=1),
        _row(probe_id="p_fail", status="fail", offset_s=2),
        _row(probe_id="p_skip", status="skip", offset_s=3),
    ]
    _, html = _render(tmp_path, rows)
    for color in ("#1a7f37", "#9a6700", "#cf222e", "#8c959f"):
        assert color in html, f"status color {color} missing"
    assert "Status strip" in html
    assert "Latency per probe" in html
    assert "Runs over time" in html
    assert "Data (" in html


def test_sparkline_varied_series_is_polyline(tmp_path: Path) -> None:
    rows = [_row(probe_id="p", latency_ms=10.0 + i * 5.0, offset_s=float(i)) for i in range(6)]
    _, html = _render(tmp_path, rows)
    assert "<polyline" in html
    assert html.count(",") > 6  # plotted points carry x,y pairs
    assert "min 10.0 ms" in html
    assert "max 35.0 ms" in html


def test_sparkline_flat_series_degenerates_to_marker(tmp_path: Path) -> None:
    rows = [_row(probe_id="flat", latency_ms=7.0, offset_s=float(i)) for i in range(3)]
    _, html = _render(tmp_path, rows)
    assert "<polyline" not in html
    assert "<circle" in html
    assert "flat latency series" in html


def test_unknown_status_gets_neutral_gray(tmp_path: Path) -> None:
    _, html = _render(tmp_path, [_row(status="weird_drift")])
    assert "#d0d7de" in html
    assert "weird_drift" in html  # surfaced, escaped, in the data table


def test_non_numeric_ts_row_is_skipped(tmp_path: Path) -> None:
    bad = _row()
    bad["ts"] = "not-a-number"
    _, html = _render(tmp_path, [bad, _row(probe_id="good")])
    assert "good" in html
    assert "not-a-number" not in html


def test_empty_history_renders_valid_document(tmp_path: Path) -> None:
    out, html = _render(tmp_path, [])
    assert html.startswith("<!DOCTYPE html>")
    assert html.rstrip().endswith("</html>")
    assert "0 probe rows" in html
    assert out.exists()


def test_non_finite_latency_renders_em_dash(tmp_path: Path) -> None:
    weird = _row()
    weird["latency_ms"] = float("nan")
    _, html = _render(tmp_path, [weird])
    assert "—" in html
    assert "nan" not in html.lower()


def test_data_table_capped_at_max_rows(tmp_path: Path) -> None:
    rows = [_row(run_id=f"hc-r{i}", offset_s=float(i)) for i in range(MAX_TABLE_ROWS + 50)]
    _, html = _render(tmp_path, rows)
    assert f"Data ({MAX_TABLE_ROWS} newest rows)" in html
    # only the data table emits run ids as table cells; the strip/runs
    # sections cap out at MAX_TREND_RUNS and use attrs, not cells
    assert html.count("<td>hc-r") == MAX_TABLE_ROWS


def test_run_sections_keep_the_newest_120(tmp_path: Path) -> None:
    """MAX_TREND_RUNS trims the run-level sections to the NEWEST slice:
    the strip carries exactly 120 run columns, newest kept, oldest
    dropped from the run sections (the capped data table may still show
    the row itself — a different cap)."""
    total = MAX_TREND_RUNS + 10
    rows = [
        _row(run_id=f"hc-run-{i:03d}", probe_id=f"p{i:03d}", offset_s=float(i))
        for i in range(total)
    ]
    _, html = _render(tmp_path, rows)
    # the status strip renders one <th title="RUN_ID"> column per KEPT run
    assert html.count('<th title="hc-run-') == MAX_TREND_RUNS
    newest = f'<span class="muted">hc-run-{total - 1:03d}</span>'
    assert newest in html  # newest kept
    assert '<span class="muted">hc-run-000</span>' not in html  # oldest dropped
    assert f"<td>hc-run-{total - 1:03d}</td>" in html  # newest in the data table too


def test_out_of_range_ts_row_is_skipped(tmp_path: Path) -> None:
    """A FINITE but absurd ts (1e12 — year ~33658) never reaches
    datetime.fromtimestamp: the row is skipped, rendering survives, in
    both the HTML and the text renderer."""
    drifted = _row(run_id="hc-drift", probe_id="ts_out_of_range", offset_s=0)
    drifted["ts"] = 1_000_000_000_000.0
    good = _row(run_id="hc-good", probe_id="good", offset_s=1)
    _, html = _render(tmp_path, [drifted, good])
    assert "good" in html  # rendering survived
    assert "ts_out_of_range" not in html  # the drifted row is gone
    assert "hc-drift" not in html

    text = render_trends_text([drifted, good])
    assert "good" in text
    assert "ts_out_of_range" not in text


# ── text fallback ─────────────────────────────────────────────────────────────


def test_text_fallback_table(tmp_path: Path) -> None:
    rows = [
        _row(probe_id="compress_retrieve", status="warn", latency_ms=40.25, detail="weak ratio"),
    ]
    text = render_trends_text(rows)
    assert "vesma health trends" in text
    assert "compress_retrieve" in text
    assert "warn" in text
    assert "40.2" in text
    assert "weak ratio" in text
    # control characters never survive into the text table
    assert "\r" not in text


def test_text_fallback_empty(tmp_path: Path) -> None:
    text = render_trends_text([])
    assert "0 rows" in text


def test_text_fallback_escapes_bracket_cells_for_markup_console(tmp_path: Path) -> None:
    """Wave-3 residual: the text table reaches a markup-enabled
    ``Console.print`` (health_cmd's ``console``), so every dynamic text
    cell must come out rich-markup-escaped — pre-78decc8 store rows hold
    raw bracket-bearing crash details (that era's sink gate allowed
    brackets), and a live closing-tag shape would raise MarkupError
    mid-table. The escaped form visible in the returned string is the
    honest pin; the Console print proves the seam end-to-end."""
    row = _row(detail="[red]boom details", run_id="hc[/x]-1")
    text = render_trends_text([row])
    assert "\\[red]boom details" in text  # detail escaped in the returned string
    assert "hc\\[/x]-1" in text  # id cells escaped too (uniform policy)
    out = StringIO()
    Console(file=out, width=200, markup=True).print(text)
    assert "[red]boom details" in out.getvalue()  # literal, never a live tag
