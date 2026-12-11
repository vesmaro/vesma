"""Static-HTML trend rendering for the health-check history (card 5a3651de).

``render_trends_html(rows, *, out_path) -> Path`` produces a
SELF-CONTAINED static page: inline CSS, inline SVG sparklines, zero
network — no external CDN, fonts or scripts (the autoresearch-dashboard
discipline; the file renders offline from ``file://``). Every dynamic
string passes :func:`html.escape` before interpolation; numbers are
formatted through bounded formatters, never raw ``repr`` — a hostile
value in the history cannot break out into the markup.

Input rows are the dicts :meth:`MetricsStore.health_check_history`
returns (``ts``/``run_id``/``probe_id``/``surface``/``status``/
``latency_ms``/``metrics``/``detail``, newest first). The renderer is
defensive: a row whose ``ts`` is not a number — or is a FINITE number
outside the plausible epoch window (negative, or past the year-2100
cap; ``1e12``-class drift must never reach ``datetime.fromtimestamp``)
— is skipped, non-finite latencies render as an em dash, unknown
statuses get the neutral gray — rendering must survive drifted
history, not crash on it.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Any

from rich.markup import escape as rich_escape

__all__ = [
    "MAX_TABLE_ROWS",
    "MAX_TREND_RUNS",
    "MAX_VALID_TS",
    "render_trends_html",
    "render_trends_text",
]

#: The born-final probe-status enum (mirrors
#: ``vesma.health.protocol.ProbeStatus``; the sink's CHECK enforces it at
#: write time — here it only drives colors and ordering).
STATUS_ORDER: tuple[str, ...] = ("ok", "warn", "fail", "skip")

#: Status strip palette (inline SVG/CSS fills — no external assets).
STATUS_COLORS: dict[str, str] = {
    "ok": "#1a7f37",
    "warn": "#9a6700",
    "fail": "#cf222e",
    "skip": "#8c959f",
}
_UNKNOWN_COLOR = "#d0d7de"  # statuses outside the enum (drifted history)

#: Render caps — the renderer draws the NEWEST slice, never unbounded
#: markup (a 90-day history at one-minute runs would be megabytes of SVG).
MAX_TREND_RUNS = 120
MAX_TABLE_ROWS = 500

#: Upper epoch bound for a row's ``ts`` (2100-01-01 UTC). A FINITE but
#: out-of-range stamp (``1e12``-class drift) is refused in
#: :func:`_clean_rows` — passing it to ``datetime.fromtimestamp`` would
#: crash the renderer (OverflowError/OSError/ValueError depending on the
#: platform), and rendering must survive drifted history.
MAX_VALID_TS = 4102444800.0

_SPARK_W = 420
_SPARK_H = 80
_SPARK_PAD = 6.0

_PAGE_CSS = """\
body{font-family:system-ui,sans-serif;margin:1.5rem;color:#1f2328;background:#fff}
h1{font-size:1.4rem}h2{font-size:1.1rem;margin-top:1.8rem}
table{border-collapse:collapse;font-size:.85rem;margin-top:.5rem}
th,td{border:1px solid #d0d7de;padding:.25rem .5rem;text-align:left}
th{background:#f6f8fa}td.num{text-align:right;font-variant-numeric:tabular-nums}
.strip td.cell{width:14px;height:14px;padding:0}
.leg span.k{display:inline-block;width:10px;height:10px;margin-right:4px}
.muted{color:#59636e;font-size:.85rem}
svg.chart{border:1px solid #d0d7de;background:#fff}
"""


def _fmt_ts(ts: float) -> str:
    """UTC ``YYYY-mm-dd HH:MM:SSZ`` stamp — the sidecar's epoch convention."""
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M:%SZ")


def _clean_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Coerce reader rows into renderer-safe dicts; unplaceable rows skip.

    ``ts`` must parse to a finite float inside ``[0, MAX_VALID_TS]``
    (it anchors everything); every
    string field is coerced via ``str()`` (the HTML layer escapes them);
    ``latency_ms`` keeps ``None`` when not a finite number (rendered as
    an em dash); ``metrics`` keeps dicts only.
    """
    clean: list[dict[str, Any]] = []
    for row in rows:
        try:
            ts = float(row["ts"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(ts) or ts < 0 or ts > MAX_VALID_TS:
            continue
        latency = row.get("latency_ms")
        latency_f: float | None = None
        if latency is not None:
            try:
                latency_f = float(latency)
            except (TypeError, ValueError, OverflowError):
                latency_f = None
        if latency_f is not None and not math.isfinite(latency_f):
            latency_f = None
        metrics = row.get("metrics")
        clean.append(
            {
                "ts": ts,
                "run_id": str(row.get("run_id", "")),
                "probe_id": str(row.get("probe_id", "")),
                "surface": str(row.get("surface", "")),
                "status": str(row.get("status", "")),
                "latency_ms": latency_f,
                "metrics": metrics if isinstance(metrics, dict) else {},
                "detail": str(row.get("detail", "")),
            }
        )
    return clean


def _sparkline_svg(values: list[float]) -> str:
    """Inline SVG polyline over ascending latency samples (bounded markup)."""
    if not values:
        return '<span class="muted">no samples</span>'
    if len(values) == 1 or max(values) - min(values) < 1e-9:
        # flat series: a single mid-height marker (a degenerate polyline
        # would render an invisible zero-length line)
        y = _SPARK_H / 2
        return (
            f'<svg class="chart" width="{_SPARK_W}" height="{_SPARK_H}"'
            f' role="img" aria-label="flat latency series">'
            f'<circle cx="{_SPARK_W / 2:.1f}" cy="{y:.1f}" r="3" fill="#1a7f37"/>'
            f'<line x1="{_SPARK_PAD}" y1="{y:.1f}" x2="{_SPARK_W - _SPARK_PAD:.1f}"'
            f' y2="{y:.1f}" stroke="#d0d7de"/></svg>'
        )
    lo, hi = min(values), max(values)
    span = hi - lo
    n = len(values)
    pts: list[str] = []
    for i, v in enumerate(values):
        x = _SPARK_PAD + i * (_SPARK_W - 2 * _SPARK_PAD) / (n - 1)
        y = _SPARK_H - _SPARK_PAD - (v - lo) / span * (_SPARK_H - 2 * _SPARK_PAD)
        pts.append(f"{x:.1f},{y:.1f}")
    return (
        f'<svg class="chart" width="{_SPARK_W}" height="{_SPARK_H}"'
        f' role="img" aria-label="latency sparkline, min {lo:.1f} ms, max {hi:.1f} ms">'
        f'<polyline points="{" ".join(pts)}" fill="none" stroke="#0969da"'
        f' stroke-width="1.5"/></svg>'
    )


def _status_cell(status: str) -> str:
    color = STATUS_COLORS.get(status, _UNKNOWN_COLOR)
    return f'<td class="cell" bgcolor="{color}" title="{escape(status)}"></td>'


def render_trends_html(rows: Iterable[Mapping[str, Any]], *, out_path: Path) -> Path:
    """Render the history rows into a self-contained HTML file.

    Sections: runs-over-time (stacked status bars + counts), the
    probe-by-run status strip, per-probe latency sparklines, and the raw
    data table (newest first, capped). Returns ``out_path``; creates
    parent directories. Zero network: no scripts, no external refs.
    """
    clean = _clean_rows(rows)
    clean.sort(key=lambda r: r["ts"], reverse=True)  # normalize: newest first

    # ── group into runs (oldest→newest for the time axis), newest capped ──
    runs: dict[str, list[dict[str, Any]]] = {}
    for row in clean:
        runs.setdefault(row["run_id"], []).append(row)
    ordered_runs = sorted(runs.items(), key=lambda kv: min(r["ts"] for r in kv[1]))
    if len(ordered_runs) > MAX_TREND_RUNS:
        ordered_runs = ordered_runs[-MAX_TREND_RUNS:]
    run_ids = [rid for rid, _ in ordered_runs]
    probe_ids = sorted({r["probe_id"] for r in clean})

    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        "<title>vesma health trends</title>",
        f"<style>{_PAGE_CSS}</style></head><body>",
        "<h1>vesma health check — trends</h1>",
        f'<p class="muted">generated {_fmt_ts(datetime.now(UTC).timestamp())} · '
        f"{len(clean)} probe rows · {len(runs)} runs · "
        f"{len(probe_ids)} probes · offline static page</p>",
    ]

    # ── runs over time: stacked status bar + counts per run ──────────────
    parts.append("<h2>Runs over time</h2>")
    parts.append(
        "<table><tr><th>run (UTC)</th><th>ok</th><th>warn</th><th>fail</th>"
        "<th>skip</th><th>mix</th></tr>"
    )
    for rid, rrows in ordered_runs:
        counts = {s: 0 for s in STATUS_ORDER}
        counts["other"] = 0
        for r in rrows:
            counts[r["status"] if r["status"] in counts else "other"] += 1
        total = max(1, len(rrows))
        segs = "".join(
            f'<span class="k" style="background:{STATUS_COLORS[s]}"></span>'
            for s in STATUS_ORDER
            if counts[s]
        )
        bar_w = 160.0
        seg_rects: list[str] = []
        x = 0.0
        for s in STATUS_ORDER:
            w = counts[s] / total * bar_w
            if w > 0:
                seg_rects.append(
                    f'<rect x="{x:.1f}" y="2" width="{w:.1f}" height="12"'
                    f' fill="{STATUS_COLORS[s]}"/>'
                )
            x += w
        if counts["other"]:
            w = counts["other"] / total * bar_w
            seg_rects.append(
                f'<rect x="{x:.1f}" y="2" width="{w:.1f}" height="12" fill="{_UNKNOWN_COLOR}"/>'
            )
        bar = (
            f'<svg width="{bar_w:.0f}" height="16" role="img"'
            f' aria-label="status mix">{"".join(seg_rects)}</svg>'
        )
        legend = f'<span class="leg">{segs or ""}</span>' if segs else ""
        parts.append(
            f"<tr><td>{escape(_fmt_ts(min(r['ts'] for r in rrows)))} "
            f'<span class="muted">{escape(rid)}</span></td>'
            f'<td class="num">{counts["ok"]}</td>'
            f'<td class="num">{counts["warn"]}</td>'
            f'<td class="num">{counts["fail"]}</td>'
            f'<td class="num">{counts["skip"]}</td>'
            f"<td>{bar} {legend}</td></tr>"
        )
    parts.append("</table>")

    # ── status strip: one row per probe, one colored cell per run ────────
    if probe_ids and run_ids:
        parts.append("<h2>Status strip</h2>")
        by_probe_run: dict[tuple[str, str], str] = {
            (r["probe_id"], r["run_id"]): r["status"] for r in clean
        }
        parts.append('<table class="strip"><tr><th>probe \\ run →</th>')
        for rid in run_ids:
            parts.append(f'<th title="{escape(rid)}">·</th>')
        parts.append("</tr>")
        for pid in probe_ids:
            parts.append(f"<tr><td>{escape(pid)}</td>")
            for rid in run_ids:
                status = by_probe_run.get((pid, rid))
                parts.append(_status_cell(status) if status else '<td class="cell"></td>')
            parts.append("</tr>")
        parts.append("</table>")
        legend = " ".join(
            f'<span class="k" style="background:{STATUS_COLORS[s]}"></span>{s}'
            for s in STATUS_ORDER
        )
        parts.append(
            f'<p class="muted">legend: {legend} '
            f'<span class="k" style="background:{_UNKNOWN_COLOR}"></span>other · '
            "columns are runs, oldest → newest; blank = probe absent in run</p>"
        )

    # ── per-probe latency sparklines ─────────────────────────────────────
    if probe_ids:
        parts.append("<h2>Latency per probe</h2>")
        parts.append(
            "<table><tr><th>probe</th><th>surface</th><th>sparkline</th>"
            "<th>min ms</th><th>max ms</th><th>last ms</th></tr>"
        )
        for pid in probe_ids:
            probe_rows = [r for r in clean if r["probe_id"] == pid]
            probe_rows.sort(key=lambda r: r["ts"])  # oldest → newest samples
            samples = [r["latency_ms"] for r in probe_rows if r["latency_ms"] is not None]
            vals = [max(0.0, v) for v in samples]  # negative latency is drift
            lo = min(vals) if vals else None
            hi = max(vals) if vals else None
            last = vals[-1] if vals else None
            parts.append(
                f"<tr><td>{escape(pid)}</td>"
                f"<td>{escape(probe_rows[0]['surface'])}</td>"
                f"<td>{_sparkline_svg(vals)}</td>"
                f'<td class="num">{"—" if lo is None else f"{lo:.1f}"}</td>'
                f'<td class="num">{"—" if hi is None else f"{hi:.1f}"}</td>'
                f'<td class="num">{"—" if last is None else f"{last:.1f}"}</td></tr>'
            )
        parts.append("</table>")

    # ── data table (newest slice, capped) ────────────────────────────────
    parts.append(f"<h2>Data ({min(len(clean), MAX_TABLE_ROWS)} newest rows)</h2>")
    parts.append(
        "<table><tr><th>ts (UTC)</th><th>run_id</th><th>probe</th><th>surface</th>"
        "<th>status</th><th>latency ms</th><th>metrics</th><th>detail</th></tr>"
    )
    for r in clean[:MAX_TABLE_ROWS]:
        lat = "—" if r["latency_ms"] is None else f"{r['latency_ms']:.1f}"
        metrics = ", ".join(
            f"{escape(str(k))}={escape(str(v))}" for k, v in sorted(r["metrics"].items())
        )
        parts.append(
            f"<tr><td>{escape(_fmt_ts(r['ts']))}</td>"
            f"<td>{escape(r['run_id'])}</td>"
            f"<td>{escape(r['probe_id'])}</td>"
            f"<td>{escape(r['surface'])}</td>"
            f"<td>{escape(r['status'])}</td>"
            f'<td class="num">{escape(lat)}</td>'
            f"<td>{metrics}</td>"
            f"<td>{escape(r['detail'])}</td></tr>"
        )
    parts.append("</table></body></html>")

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(parts), encoding="utf-8")
    return out_path


def render_trends_text(rows: Iterable[Mapping[str, Any]]) -> str:
    """Plain-text fallback table (the CLI's stdout form), newest first.

    Dynamic text cells (detail, run_id, probe_id, surface, status) are
    rich-markup-escaped via the official :func:`rich.markup.escape`:
    the CLI prints this table through a markup-enabled Console, and
    pre-78decc8 store rows hold raw bracket-bearing crash details.
    """
    clean = _clean_rows(rows)
    clean.sort(key=lambda r: r["ts"], reverse=True)
    header = (
        f"{'ts (UTC)':<21} {'run_id':<22} {'probe_id':<26} {'surface':<14} "
        f"{'status':<6} {'latency_ms':>10}  detail"
    )
    lines = [
        f"vesma health trends — {len(clean)} rows (newest first)",
        header,
        "-" * len(header),
    ]
    for r in clean[:MAX_TABLE_ROWS]:
        lat = "—" if r["latency_ms"] is None else f"{r['latency_ms']:.1f}"
        detail = "".join(c if c.isprintable() else " " for c in r["detail"])[:60]
        # Official rich.markup.escape on every dynamic text cell, AFTER
        # truncation (truncate→escape stays correct with the official
        # API): the markup-enabled CLI Console must never parse stored
        # text as styling — the id cells are sink-gated but brackets
        # pass the gate, so all five cells escape uniformly.
        lines.append(
            f"{_fmt_ts(r['ts']):<21} {rich_escape(r['run_id'][:22]):<22} "
            f"{rich_escape(r['probe_id'][:26]):<26} {rich_escape(r['surface'][:14]):<14} "
            f"{rich_escape(r['status'][:6]):<6} {lat:>10}  {rich_escape(detail)}"
        )
    return "\n".join(lines) + "\n"
