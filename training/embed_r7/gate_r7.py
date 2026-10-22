#!/usr/bin/env python3
"""Round-7 single-shot gate runner — prereg thresholds UNCHANGED (round-7
prereg §4: gates inherited from round-6 unchanged).

Mechanics = round-5 gate (training.embed_r5.gate_r5) VERBATIM — same
NanoProvider harness, same prod plumbing assert (stored characterization
numbers, engine runtime ORT 1.27), same threshold table, same monitored
surfaces, same g6a delegation to gate_latency.py (engine runtime), same
refusal to run on a non-chosen artifact. Only the report kind and the
run-context strings differ.

Runs EXACTLY ONCE on the chosen final artifact
(export/int8-dynamic/model.onnx — the prereg-fixed form). Population =
sealed gate set (default cb367577, 180 pairs; ADOPT addendum-2 bdb6238
adds --gate-set/--expected-gate-sha/--distractor-pool for the gate-set-B
dispatch), one pass, no re-rolls, no post-hoc checkpoint switching.
Honest REJECT is a final legal outcome.

Binding gates (round-5 prereg §4.1, inherited unchanged):
  g1   S1m no-harm >= 0.9252  (judged c2ce056d, production mechanics —
       runs ONCE separately via gate_s1m_candidate.py --artifact)
  gX0  |delta| mono control median vs prod 0.8982 <= 0.005
  seed-dup (n=22) median >= 0.85 AND share(cos>=0.85) >= 0.50
  llm      (n=68) median >= 0.93 AND share(cos>=0.85) >= 0.90
  g6a  mean latency <= 45 ms (§A.2, engine runtime)
  g7   artifact size <= 60 MB
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

TRAIN_DIR = Path(__file__).resolve().parents[1]  # vesma/training
if str(TRAIN_DIR.parent) not in sys.path:
    sys.path.insert(0, str(TRAIN_DIR.parent))

from training.embed_r5.gate_r5 import main as gate_main  # noqa: E402  (proven round-5 runner)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="round-7 single-shot gate pass (r5 mechanics, kind=r7)")
    ap.add_argument("--artifact-dir", required=True, type=Path,
                    help="chosen form dir (model.onnx + tokenizer.json) — the prereg-fixed int8-dynamic form")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--sibling-pop", type=Path,
                    default=TRAIN_DIR / "runs" / "embed-r7" / "sibling_pop.json")
    ap.add_argument("--skip-latency-subprocess", action="store_true")
    ap.add_argument("--paq1", action="store_true",
                    help="PA-Q1 reporting extension pass (owner prereg 2026-10-22): "
                         "adds class x direction retrieval splits, per-side mono for "
                         "candidate AND production, per-pair rank dump, G1..G5 verdict "
                         "to the report. Measurement mechanics unchanged (r5 verbatim).")
    ap.add_argument("--gate-set", type=Path, default=None,
                    help="ADOPT addendum-2 (bdb6238): sealed gate set jsonl override "
                         "(default = set A cb367577)")
    ap.add_argument("--expected-gate-sha", default=None,
                    help="ADOPT addendum-2 (bdb6238): expected gate set sha256 "
                         "(default = cb367577…)")
    ap.add_argument("--distractor-pool", type=Path, default=None,
                    help="ADOPT addendum-2 (bdb6238): frozen distractor pool json "
                         "(default = build from gate rows, run_phase0 recipe)")
    args = ap.parse_args(argv)

    out: Path = args.out
    report_path = out

    # Run the proven round-5 runner (its main() parses sys.argv) into a temp
    # path, then re-kind the report.
    tmp_out = out.with_suffix(".r5-mechanics.json")
    sys.argv = [
        "gate_r5-mechanics",
        "--artifact-dir", str(args.artifact_dir),
        "--out", str(tmp_out),
        "--sibling-pop", str(args.sibling_pop),
    ] + (["--skip-latency-subprocess"] if args.skip_latency_subprocess else []) \
      + (["--paq1"] if args.paq1 else []) \
      + (["--gate-set", str(args.gate_set)] if args.gate_set else []) \
      + (["--expected-gate-sha", args.expected_gate_sha] if args.expected_gate_sha else []) \
      + (["--distractor-pool", str(args.distractor_pool)] if args.distractor_pool else [])
    code = gate_main()
    if code != 0:
        return code

    report = json.loads(tmp_out.read_text())
    if args.paq1:
        report["kind"] = "embed-r7-paq1-gate-pass"
        report["paq1_note"] = (
            "ADOPT-phase PA-Q1 pass per owner prereg 2026-10-22 (+ addendum-2 bdb6238): "
            "the verdict is AND(G1..G5) over retrieval numbers on the sealed gate set "
            f"{report['gate_set_sha256'][:8]}… ({report['gate_set_path']}); distractor "
            f"pool: {report['distractor_pool']}. Supersedes the defective cosine "
            "framing per ArchCom 2026-10-20 (4/4); thresholds 0.93/0.90 of the old llm "
            "gate are recorded but carry NO verdict weight here. Same measured pass as "
            "the runner's single-shot discipline: one pass, no re-rolls."
        )
    else:
        report["kind"] = "embed-r7-single-shot-gate-pass"
        report["round7_note"] = (
            "round-7 decisive gate: mechanics/thresholds/population identical to round-5/6 "
            "(training.embed_r5.gate_r5); artifact form prereg-fixed to int8-dynamic; "
            "single pass, no re-rolls; the round-7 variable is llm-class data quality"
        )
    report_path.write_text(json.dumps(report, indent=1, ensure_ascii=False))
    tmp_out.unlink(missing_ok=True)
    print(f"-> {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
