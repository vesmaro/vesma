# Tools-effectiveness audit archive

Longitudinal archive of the periodic tools-effectiveness audits (ADR-0056:
methodology, thresholds, exit codes). Each audit lands as
`tools-audit-YYYY-MM-DD/{report.md, report.html, metrics.json}`; `metrics.json`
is the stored baseline and the `--baseline` input of
`scripts/audit/tools_effectiveness_audit.py`. Reproduce a run against the
stored baseline with
`make audit-tools AUDIT_WINDOW_END=<window-end date>` + `--baseline`.

| Дата | Окно | Вердикт | Ссылка |
|---|---|---|---|
| 2026-12-14 | 21 дней (2026-11-23 … 2026-12-14 UTC) | порог нарушен (exit 1): assemble 56,5% < 85%; CCR 1/2829 (0,04%) < 2%; filter-медиана 0% < 5% — ворота принятия (82–94%) и жёлтые хвосты в допуске | [tools-audit-2026-12-14](tools-audit-2026-12-14/report.md) |
