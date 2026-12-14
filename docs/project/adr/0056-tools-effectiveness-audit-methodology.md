# ADR-0056: Tools-Effectiveness Audit — Methodology and Baseline

- **Status:** Accepted — 2026-12-14 (Architectural Committee verdict; decision `149def1f-a33e-4234-921e-ae748233bbe1` recorded in the vesma store)
- **Implementation:** follow-up wave — `scripts/audit/tools_effectiveness_audit.py` (this ADR fixes the contract; the tool is not in the repo yet and must land before the next scheduled audit); first audit report `handoff/vesma-tools-effectiveness-audit-20261214.html`
- **Number:** `0056` reserved against `origin/main` `b6c28c2` (max existing ADR-0055; no race, verified 2026-12-14)

## Context

The three-week tools-effectiveness audit of 2026-11-23..2026-12-14 is complete (report: `handoff/vesma-tools-effectiveness-audit-20261214.html`). Key numbers:

- 42 MCP tools; 16 of them never called during the window.
- Memory-gate compliance in main sessions 82–94% against 45,5% in subagents.
- `vesma_assemble_context` tech-success 56,5% — broken for 43% of calls.
- 355 errors across 2 822 calls.
- Compression-to-retrieval ratio (CCR): 2 829 compressions against 1 retrieval.
- Context-filter median output reduction: 0%.

The audit was a one-off handcrafted effort over four data sources. The owner's directive of 2026-12-14: institutionalize the methodology so the audit repeats periodically with the same contract, instead of being re-derived each time.

## Decision

The methodology is fixed as a tool contract plus a baseline. One tool, one taxonomy, one verdict grammar.

### 1. The tool — `scripts/audit/tools_effectiveness_audit.py`

Follow-up wave; this ADR fixes the contract now. The tool is **read-only** and takes four arguments: `--window 21d` (audit window), `--json` (machine-readable output), `--baseline <file>` (comparison against a stored baseline), `--verdict` (gate mode — see §3).

Four source adapters:

1. **Server metrics** — `metrics.sqlite`.
2. **Service journal** — journald.
3. **Store and code_graph snapshots** — copied via sqlite `Connection.backup()` into a temp database. A filesystem `cp` of a live sqlite file is forbidden.
4. **Harness db** — `tool_usage` is recorded only since 2026-11-30. Week-1 of any older window is server-side-only and must be reported as a **blind zone, not as zero**.

### 2. Outcome taxonomy — fixed in code

Four outcomes per call: `tech-success` / `useful` / `empty` / `never-called`. A "useful outcome" is **structural** — the answer carried data or the write landed — never semantic. The read-after-write trace is the prerequisite for measuring semantic usefulness; until telemetry gap R13 closes (see §7), semantic usefulness is out of scope by construction.

### 3. Verdict mode — exit codes

| Exit code | Meaning |
|---|---|
| `0` | clean — no threshold violated |
| `1` | threshold violated (§4) |
| `2` | a source unavailable, or blind zone > 25% of the window |

### 4. Thresholds

Constants live in the tool and are duplicated here; divergence between the two is a defect. A breach fires the auto-trigger (§5) and exits `1` in `--verdict` mode.

| Threshold | Fires when |
|---|---|
| Per-tool tech-success | any tool < 85% with n ≥ 20 calls |
| Main-session gate adoption | < 80% |
| CCR (retrieval / compression) | < 2% |
| Context-filter median reduction | < 5% |

### 5. Cadence and artifact policy

Quarterly, on the first business day of the quarter; plus on owner demand; plus auto-triggered by any threshold breach above. Run artifacts go to tmp only — the repo carries only the tool and this ADR (with the baseline appendix).

### 6. Anti-goals

- No memory-content recording.
- No per-call content logging.
- Agent identity — yes; session content — no.
- No changes to the codemode coverage classifier in this wave.
- No realtime alerting.

### 7. Prerequisite for the second audit — telemetry gaps R13 first

The read-after-write trace and the project/agent columns in `assemble_metrics` must land before the next scheduled audit. Otherwise the repeat measures the same blind zones: 15 of 42 tools are invisible to both telemetry planes today.

### 8. Related change routed separately

Retention of `verb_metrics` / `assemble_metrics` at 100 days sits in ADR-0054's jurisdiction (logging architecture); the owner routes it there. This ADR does not touch retention.

## Alternatives considered

| Alternative | Why rejected |
|---|---|
| Per-project explicit grants as the primary mechanism | ceremony; silent outages return |
| Indexer runs as the user | breaks UID isolation of the graph invariants |
| Default ACLs | silent propagation into new private dirs |
| Recursive `setfacl` | escalates above the world-readable baseline |
| Text-only attribution fix | 209 refusals persisted under live instructions |
| Lax-only attribution | removes identity discipline |
| Blanket `task:`-rule relaxation | weakens the invariant without need; rename chosen instead |

## Consequences

**Positive.** Audits become repeatable under a stable contract — same taxonomy, same thresholds, same exit codes. Blind zones are made explicit (reported as blind zones) instead of silently recorded as zeros. The threshold constants are duplicated in this ADR, so drift between contract and tool is detectable.

**Negative.** The tool lands in a follow-up wave — until then the methodology is contract-only, and the audit cannot be re-run by a third party from the repo alone. The thresholds are calibrated on one audit window and may need retuning once gap R13 closes. Harness `tool_usage` exists only since 2026-11-30, so week-1 stays blind for harness-side views of any older window.

**Neutral.** Run artifacts stay in tmp; only the tool and this ADR live in the repo. The codemode coverage classifier is untouched in this wave. The `verb_metrics` / `assemble_metrics` retention change is routed to ADR-0054's owner.

## Appendix A — Baseline 2026-12-14

Per-tool table from the audit report (§4.2), badge spans converted to plain verdict words. Window of the per-call record: 14 days, zcode harness. Verdict vocabulary is the report's own: основной (core), с браком (defective), сломан (broken), не используется (unused), не вызывается (never called), единично (single-digit calls).

Week-1 of the window is covered server-side only (harness `tool_usage` starts 2026-11-30).

| Инструмент | Вызовов | Сессий | Тех.успех | Полезный исход | Вердикт |
|---|---|---|---|---|---|
| vesma_save_context | 877 | 228 | 87,8% | 87,8% | основной, с браком |
| vesma_add | 515 | 101 | 82,9% | 82,9% | основной, с браком |
| vesma_recall_context | 294 | 259 | 100% | 93,2% | основной |
| vesma_search | 274 | 95 | 99,6% | 96,7% | основной |
| vesma_assemble_context | 193 | 105 | 56,5% | 56,5% | сломан для 43% вызовов |
| vesma_workflow | 169 | 20 | 82,2% | 82,2% | с браком |
| vesma_awareness | 125 | 100 | 100% | 41% + 38% «тихо» | основной |
| vesma_usage_report | 104 | 101 | 100% | 100% | основной |
| vesma_list_recent | 86 | 58 | 100% | 93,0% | основной |
| vesma_list_graph_projects | 81 | 80 | 100% | 100% | вызов без продолжения |
| vesma_code | 26 | 9 | 65,4% | 65,4% | нестабилен |
| vesma_stats | 17 | 11 | 100% | 100% | диагностика |
| vesma_project_graph_status | 14 | 2 | 35,7% | 35,7% | сломан |
| vesma_register_project | 9 | 3 | 22,2% | 22,2% | сломан |
| vesma_agent_recall | 7 | 5 | 100% | 71,4% | почти не нужен |
| vesma_search_graph | 6 | 5 | 50,0% | 50,0% | не используется |
| vesma_import | 5 | 1 | 0% | 0% | сломан |
| vesma_ambient_brief | 3 | 2 | 100% | 66,7% | не используется |
| vesma_tags | 3 | 1 | 100% | 100% | единично |
| vesma_retrieve | 3 | 1 | 100% | 100% | единично |
| vesma_list_tags | 2 | 2 | 100% | 100% | единично |
| vesma_compress | 2 | 1 | 100% | 100% | единично |
| vesma_index_project | 2 | 1 | 100% | 100% | единично |
| vesma_delete_graph_project | 2 | 1 | 100% | 100% | единично |
| vesma_auto_collect_status | 2 | 2 | 100% | 100% | единично |
| vesma_context_rewrite | 1 | 1 | 100% | 100% | мост не работает |
| vesma_align_prefix | 0 | — | 0 | — | не вызывается |
| vesma_check_graph_coverage | 0 | — | 0 | — | не вызывается |
| vesma_export | 0 | — | 0 | — | не вызывается |
| vesma_filter | 0 | — | 0 | — | не вызывается |
| vesma_get_code_snippet | 0 | — | 0 | — | не вызывается |
| vesma_get_file_outline | 0 | — | 0 | — | не вызывается |
| vesma_get_graph_schema | 0 | — | 0 | — | не вызывается |
| vesma_hooks | 0 | — | 0 | — | не вызывается |
| vesma_ingest_document | 0 | — | 0 | — | не вызывается |
| vesma_ingest_url | 0 | — | 0 | — | не вызывается |
| vesma_reprocess | 0 | — | 0 | — | не вызывается |
| vesma_tags_rename | 0 | — | 0 | — | не вызывается |
| vesma_trace_path | 0 | — | 0 | — | не вызывается |
| vesma_watch_start | 0 | — | 0 | — | не вызывается |
| vesma_watch_status | 0 | — | 0 | — | не вызывается |
| vesma_watch_stop | 0 | — | 0 | — | не вызывается |

## References

- vesma decision `149def1f-a33e-4234-921e-ae748233bbe1` — committee protocol by vesma id (team-local store reference).
- Audit report: `handoff/vesma-tools-effectiveness-audit-20261214.html` (source of Appendix A; the `.md` twin sits next to it).
- ADR-0054 — logging architecture; retention jurisdiction for `verb_metrics` / `assemble_metrics`.
- Card `eec083f3` — the audit task; findings cards `11d68715`, `5c92f625`, `867c7be5`, `bf04e174`, `1b4ab8a5`, `517fb7c6`, `173fe19b`; compaction card `657b3bd0`; graph-ghosts card `63cc8061` — team-local store references.

---
Source: Architectural Committee verdict of 2026-12-14 (decision `149def1f-a33e-4234-921e-ae748233bbe1`); authored by GCW Tech Writer from the ratified verdict; the committee chair commits after review.
