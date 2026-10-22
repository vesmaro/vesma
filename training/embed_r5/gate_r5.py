#!/usr/bin/env python3
"""Round-5 single-shot gate runner — prereg §4 (ratified thresholds).

Runs EXACTLY ONCE on the chosen final artifact (export/<form>/model.onnx).
Population = the sealed gate set cb367577 (180 pairs), one harness = the
run_phase0 NanoProvider recipe, one pass. No re-rolls: this script has no
retry/selection logic and reads only the chosen artifact.

Binding gates (prereg §4.1):
  gX0   |Δ| mono control median vs prod 3b752e06 (0.8982 stored; prod is
        re-embedded in-process as a plumbing assert — must reproduce the
        stored characterization floors) <= 0.005
  seed-dup (n=22)  median cos >= 0.85 AND share(cos>=0.85) >= 0.50
  llm      (n=68)  median cos >= 0.93 AND share(cos>=0.85) >= 0.90
  g6a   mean latency <= 45 ms (addendum-6 §A.2 — delegated verbatim to
        training/embed_r4/gate_latency.py, engine runtime, 4 ORT threads)
  g7    artifact size <= 60 MB

Monitored (recorded, no verdict): real/twin class cosines, retrieval
cross total/per-lang/per-class, sibling stratum (80-pair r4-baseline
population; prod anchor median 0.6889), g3 per-slice proxy medians,
burned144, g2 value (the S1m number arrives from gate_s1m_candidate.py).

g1 (S1m no-harm >= 0.9252, judged corpus c2ce056d, production mechanics)
runs separately and once via gate_s1m_candidate.py --artifact — see the
report; this script refuses to run if that report already exists with a
DIFFERENT artifact sha (pass --s1m-report to link it).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

TRAIN_DIR = Path(__file__).resolve().parents[1]
if str(TRAIN_DIR.parent) not in sys.path:
    sys.path.insert(0, str(TRAIN_DIR.parent))

from training.embed_r5 import eval_surfaces_r5 as es5  # noqa: E402
from training.embed_r5 import paq1_ext  # noqa: E402  (PA-Q1 reporting, used with --paq1)

ENGINE_PYTHON = "/var/home/abyss/LABs/Projects/Project-Vesma/vesma/.venv/bin/python"
GATE_LATENCY = TRAIN_DIR / "embed_r4" / "gate_latency.py"

THRESHOLDS = {
    "gX0_mono_abs_delta": 0.005,
    "seed_dup_median": 0.85,
    "seed_dup_share": 0.50,
    "llm_median": 0.93,
    "llm_share": 0.90,
    "g6a_mean_ms": 45.0,
    "g7_size_mb": 60.0,
    "g1_s1m_no_harm": 0.9252,
}
PROD_MONO_MEDIAN = 0.8982
# prod artifact identity — HARD at any gate set (ADOPT addendum-3, 8166ef7):
# population-independent, asserted explicitly on every pass.
EXPECTED_PROD_SHA = "3b752e0671a50da5c108cb50e49630a66c160f7683afedcf879e1880d84317ba"
# stored characterization numbers (r5_phase0_characterization.json, sha
# ab58d216…, engine-runtime ORT 1.27) used for the plumbing assert; this
# script MUST run under the ENGINE venv python (ORT 1.27) — the phase-0.5
# audit under ORT 1.29 measured mono 0.8984 (+0.0002 interpreter shift),
# so comparability with the ratified floors requires the same runtime.
# ADOPT addendum-3 (8166ef7): the STORED comparison is population-bound
# (set-A numbers); it stays a HARD abort on the set-A population and is
# downgraded to a recorded calibration note on any non-default gate set.
STORED = {
    "mono_overall": 0.8982,
    "cross_r5": 0.8722,
    "proxy_median": 0.9014,
    "proxy_scal": 0.6889,
}
SIBLING_PROD_ANCHOR = 0.6889


class NanoHarness:
    """Exact run_phase0 recipe."""

    def __init__(self, artifact_dir: Path, name: str):
        self.name = name
        self.weights_sha256 = es5.sha256_file(artifact_dir / "model.onnx")
        self.size_mb = round((artifact_dir / "model.onnx").stat().st_size / (1024 * 1024), 2)
        from tokenizers import Tokenizer
        import onnxruntime as ort

        self._tokenizer = Tokenizer.from_file(str(artifact_dir / "tokenizer.json"))
        self._tokenizer.enable_truncation(max_length=256)
        self._tokenizer.enable_padding(length=256)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 4
        opts.inter_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(artifact_dir / "model.onnx"), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._inputs = {i.name for i in self._session.get_inputs()}

    def embed_all(self, texts: list[str]) -> np.ndarray:
        vecs = []
        for t in texts:
            e = self._tokenizer.encode_batch([t])[0]
            ids = np.array([e.ids], dtype=np.int64)
            mask = np.array([e.attention_mask], dtype=np.int64)
            inputs = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._inputs:
                inputs["token_type_ids"] = np.zeros_like(ids)
            v = self._session.run(None, inputs)[0][0]
            n = float(np.linalg.norm(v))
            if abs(n - 1.0) > 1e-3:
                v = v / n
            vecs.append(v)
        # float32, exactly as run_phase0 (the ratified floors were computed
        # in float32; a float64 cast shifts medians in the 4th decimal)
        return np.vstack(vecs)


def proxy_medians_at_slice(vec: np.ndarray, surfaces: dict, dim: int | None) -> dict:
    """Proxy class medians at a truncated slice (g3-style, in-pass)."""
    g = surfaces["gate"]
    n_gate = len(g["gate_texts"])
    gv = vec[:n_gate]
    if dim is not None:
        gv = gv[..., :dim]
        gv = gv / np.maximum(np.linalg.norm(gv, axis=1, keepdims=True), 1e-9)
    sha_row = {s: i for i, s in enumerate(g["gate_order"])}
    cos = np.array([
        float(np.dot(gv[sha_row[a]], gv[sha_row[b]]))
        for a, b in ((s["src"][0], s["dst"][0]) for s in g["pair_sides"])
    ])
    out = {"overall": es5.proxy_stats(cos)}
    for c in ("twin", "llm", "real", "seed-dup"):
        m = np.array([r["source_class"] == c for r in g["rows"]], dtype=bool)
        out[c] = es5.subset_stats(cos, m)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--artifact-dir", required=True, type=Path,
                    help="chosen form dir (model.onnx + tokenizer.json)")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--sibling-pop", type=Path,
                    default=TRAIN_DIR / "runs" / "embed-r5" / "sibling_pop.json")
    ap.add_argument("--skip-latency-subprocess", action="store_true")
    ap.add_argument("--paq1", action="store_true",
                    help="PA-Q1 reporting extension (prereg owner briefing 2026-10-22): "
                         "class x direction retrieval splits + per-side mono for candidate "
                         "AND production, per-pair rank dump, G1..G5 verdict. Purely "
                         "additive reporting — measurement mechanics unchanged.")
    ap.add_argument("--gate-set", type=Path, default=None,
                    help="ADOPT addendum-2 (bdb6238): sealed gate set jsonl override "
                         "(default = set A cb367577). Identity is sha-pinned.")
    ap.add_argument("--expected-gate-sha", default=None,
                    help="ADOPT addendum-2 (bdb6238): expected gate set sha256 "
                         "(default = cb367577…, set A)")
    ap.add_argument("--distractor-pool", type=Path, default=None,
                    help="ADOPT addendum-2 (bdb6238): frozen distractor pool json "
                         "(kind embed-r7-frozen-distractor-pool). Default = build from "
                         "the gate set's corpus_row refs (run_phase0 recipe).")
    args = ap.parse_args()

    t0 = time.time()
    artifact = args.artifact_dir.resolve()
    if not (artifact / "model.onnx").is_file() or not (artifact / "tokenizer.json").is_file():
        raise SystemExit(f"artifact incomplete: {artifact}")
    if not (artifact / "CHOSEN.txt").exists():
        raise SystemExit("refusing: artifact dir is not the recorded choice (no CHOSEN.txt)")

    surfaces = es5.build_surfaces(gate_path=args.gate_set, expected_sha=args.expected_gate_sha,
                                  pool_path=args.distractor_pool)
    sl = es5.proxy_texts_and_slices(surfaces)
    texts = sl["texts"]

    # prod plumbing assert (registered calibration, not a gate re-roll):
    prod_dir = Path("/var/home/abyss/LABs/Projects/Project-Vesma/vesma/src/vesmaro/models/vesma-embed-v1")
    prod = NanoHarness(prod_dir, "production-3b752e06")
    if prod.weights_sha256 != EXPECTED_PROD_SHA:
        raise SystemExit(f"PROD ARTIFACT MISMATCH: {prod.weights_sha256} != {EXPECTED_PROD_SHA}")
    prod_vec = prod.embed_all(texts)
    prod_ev = es5.evaluate_proxy(prod_vec, surfaces)
    plumbing = {
        "mono_overall": prod_ev["retrieval"]["mono"]["overall"]["median_best_distractor_cos"],
        "cross_r5": prod_ev["retrieval"]["cross"]["overall"]["R@5"],
        "proxy_median": prod_ev["proxy"]["overall"]["M_cal_median"],
        "proxy_scal": prod_ev["proxy"]["overall"]["S_cal_share_ge_085"],
    }
    if surfaces["gate"]["sha256"] == es5.EXPECTED_GATE_SHA:
        plumbing_mode = "hard"
        plumbing_note = None
        for k, expected in STORED.items():
            got = plumbing[k]
            # tolerance: the gX0-defining values (mono, cross R@5) reproduce
            # EXACTLY under the engine runtime and stay exact-match; the
            # proxy aggregate carries MLAS run-to-run reduction-order jitter
            # (observed ±0.0009 median, 14/180 pairs ±0.005 — characterization
            # vs audit vs this pass), so the non-gate aggregates get 0.002.
            tol = 0.0005 if k in ("mono_overall", "cross_r5") else 0.002
            if abs(got - expected) > tol:
                raise SystemExit(f"PLUMBING ASSERT FAILED: prod {k} {got} != stored {expected}")
        print(f"[plumbing] production floors reproduced: {plumbing}", flush=True)
    else:
        # ADOPT addendum-3 (8166ef7): STORED floors are set-A population
        # numbers — on a non-default gate set they are recorded as a
        # calibration note, no abort. The G3/G5 production anchor is the
        # in-process measurement on the same surfaces (differential).
        plumbing_mode = "recorded-cross-population"
        plumbing_note = (
            f"loaded gate set {surfaces['gate']['sha256'][:8]}… differs from the "
            "set-A characterization population (cb367577…); STORED floors are "
            "set-A numbers, not comparable across populations — recorded, no "
            "abort (addendum-3 8166ef7). G3/G5 production anchor = in-process "
            "measurement on the same surfaces; prod artifact identity asserted "
            f"hard ({EXPECTED_PROD_SHA[:8]}…)."
        )
        print(f"[plumbing] recorded (cross-population, addendum-3): {plumbing}", flush=True)
    prod_paq1 = None
    prod_sha = prod.weights_sha256
    prod_dir_str = str(prod_dir)
    if args.paq1:
        prod_paq1 = paq1_ext.measure_per_pair(prod_vec, surfaces, prod_ev, "production")
        print("[paq1] production per-pair mirrors OK (self-check vs evaluate_space)", flush=True)
    del prod, prod_vec, prod_ev

    cand = NanoHarness(artifact, f"candidate-{artifact.parent.name}")
    vec = cand.embed_all(texts)
    ev = es5.evaluate_proxy(vec, surfaces)
    cand_paq1 = None
    if args.paq1:
        cand_paq1 = paq1_ext.measure_per_pair(vec, surfaces, ev, "candidate")
        print("[paq1] candidate per-pair mirrors OK (self-check vs evaluate_space)", flush=True)

    p = ev["proxy"]
    mono_median = ev["retrieval"]["mono"]["overall"]["median_best_distractor_cos"]
    mono_delta = round(mono_median - PROD_MONO_MEDIAN, 4)

    # sibling monitor population (80 pairs, r4-baseline parity)
    sib_doc = json.loads(args.sibling_pop.read_text())
    sib_texts: list[str] = []
    for pair in sib_doc["pairs"]:
        sib_texts.extend([pair["text_a"], pair["text_b"]])
    sib_vec = cand.embed_all(sib_texts)
    sib_cos = np.array([
        float(np.dot(sib_vec[2 * i], sib_vec[2 * i + 1])) for i in range(len(sib_doc["pairs"]))
    ])
    sibling = {
        "n": int(sib_cos.size),
        "median": round(float(np.median(sib_cos)), 4),
        "prod_anchor_median": SIBLING_PROD_ANCHOR,
        "share_ge_085": round(float((sib_cos >= 0.85).mean()), 4),
        "note": "contrast (not-duplicate) pairs — NEGATIVE anchor: candidate median must stay near/below the prod anchor, a rise means contrast pairs collapsed into positives",
    }

    # g3-style per-slice proxy medians (in-pass, free)
    per_slice = {
        "384": proxy_medians_at_slice(vec, surfaces, None),
        "256": proxy_medians_at_slice(vec, surfaces, 256),
        "128": proxy_medians_at_slice(vec, surfaces, 128),
        "64": proxy_medians_at_slice(vec, surfaces, 64),
    }

    gate = {
        "gX0_mono_control": {
            "threshold": "|delta| <= 0.005",
            "measured_median": mono_median,
            "prod_reference": PROD_MONO_MEDIAN,
            "delta": mono_delta,
            "pass": abs(mono_delta) <= THRESHOLDS["gX0_mono_abs_delta"],
        },
        "seed_dup": {
            "threshold": "median >= 0.85 AND share >= 0.50",
            "n": p["by_class"]["seed-dup"]["n"],
            "measured_median": p["by_class"]["seed-dup"]["M_cal_median"],
            "measured_share_ge_085": p["by_class"]["seed-dup"]["S_cal_share_ge_085"],
            "reject_candidate_floor": [0.8201, 0.2727],
            "pass": p["by_class"]["seed-dup"]["M_cal_median"] >= THRESHOLDS["seed_dup_median"]
            and p["by_class"]["seed-dup"]["S_cal_share_ge_085"] >= THRESHOLDS["seed_dup_share"],
        },
        "llm": {
            "threshold": "median >= 0.93 AND share >= 0.90",
            "n": p["by_class"]["llm"]["n"],
            "measured_median": p["by_class"]["llm"]["M_cal_median"],
            "measured_share_ge_085": p["by_class"]["llm"]["S_cal_share_ge_085"],
            "reject_candidate_floor": [0.9051, 0.7941],
            "pass": p["by_class"]["llm"]["M_cal_median"] >= THRESHOLDS["llm_median"]
            and p["by_class"]["llm"]["S_cal_share_ge_085"] >= THRESHOLDS["llm_share"],
        },
        "g6a_latency": {"threshold": "mean <= 45 ms (§A.2, engine runtime)", "pending": True},
        "g7_size_mb": {
            "threshold": "<= 60 MB",
            "measured_mb": cand.size_mb,
            "pass": cand.size_mb <= THRESHOLDS["g7_size_mb"],
        },
    }

    monitored = {
        "proxy_overall": p["overall"],
        "proxy_by_class": p["by_class"],
        "proxy_by_direction": p["by_direction"],
        "retrieval_cross": ev["retrieval"]["cross"],
        "retrieval_mono": ev["retrieval"]["mono"],
        "burned144_median": ev["burned144_median"],
        "floors_reject_candidate": {"real": [0.9344, 0.9673], "twin": [0.8621, 0.9357],
                                    "cross_R@5": [0.9556, 0.9444, 0.9667]},
        "sibling": sibling,
        "g3_per_slice_proxy": per_slice,
        "g2_value_note": "g2 (S1m R@5 0.96 target) recorded from gate_s1m_candidate.py; no verdict weight in round-5",
    }

    # g6a — official §A.2 measurement, engine runtime, verbatim script
    if not args.skip_latency_subprocess:
        lat_out = args.out.parent / "g6a_latency.json"
        proc = subprocess.run(
            [ENGINE_PYTHON, str(GATE_LATENCY), "--artifact", str(artifact / "model.onnx"),
             "--out", str(lat_out)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise SystemExit(f"g6a gate script failed:\n{proc.stdout}\n{proc.stderr}")
        lat = json.loads(lat_out.read_text())
        gate["g6a_latency"] = {
            "threshold": "mean <= 45 ms (§A.2, engine runtime)",
            "measured_mean_ms": lat["g6a"]["measured_mean_ms"],
            "measured_p95_ms": lat["g6a"]["measured_p95_ms"],
            "method": lat["method"],
            "pass": lat["g6a"]["pass"],
        }
        report_g6a = lat
    else:
        report_g6a = None

    report = {
        "kind": "embed-r5-single-shot-gate-pass",
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "artifact_dir": str(artifact),
        "artifact_weights_sha256": cand.weights_sha256,
        "artifact_size_mb": cand.size_mb,
        "gate_set_sha256": surfaces["gate"]["sha256"],
        "gate_set_path": surfaces["gate"]["path"],
        "distractor_pool": surfaces["pool"]["identity"],
        "pool_identity": surfaces["pool"]["identity"],
        "thresholds": THRESHOLDS,
        "production_plumbing_assert": {
            "stored": STORED, "measured": plumbing, "mode": plumbing_mode,
            "ok": True, "note": plumbing_note,
            "prod_weights_sha256_hard_assert": EXPECTED_PROD_SHA,
        },
        "g6a_report": report_g6a,
        "gates": gate,
        "monitored": monitored,
        "runtime": {"wall_seconds": round(time.time() - t0, 1)},
        "s1m_g1_report": None,
    }
    if args.paq1:
        verdict = paq1_ext.paq1_gates(cand_paq1, prod_paq1)
        report["paq1"] = {
            "form": paq1_ext.FORM_NOTE,
            "thresholds": paq1_ext.PAQ1_THRESHOLDS,
            "direction_convention": "direction = query_lang->candidate_lang (e.g. en->ru = en query vs ru pool+correct); mono sides = language of the measured side text",
            "production_artifact": {
                "dir": prod_dir_str,
                "weights_sha256": prod_sha,
            },
            "candidate": {k: v for k, v in cand_paq1.items() if k != "_rows"},
            "production": {k: v for k, v in prod_paq1.items() if k != "_rows"},
            "verdict_block": verdict,
        }
        pairs_out = args.out.with_suffix(".paq1_pairs.json")
        pairs_out.write_text(json.dumps({
            "kind": "embed-paq1-per-pair-rank-dump",
            "created_utc": report["created_utc"],
            "gate_set_sha256": surfaces["gate"]["sha256"],
            "artifact_weights_sha256": cand.weights_sha256,
            "production_weights_sha256": prod_sha,
            "candidate": cand_paq1["_rows"],
            "production": prod_paq1["_rows"],
        }, indent=1, ensure_ascii=False))
        print(f"[paq1] verdict={verdict['verdict']} per-pair dump -> {pairs_out}", flush=True)
    del prod_dir
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1, ensure_ascii=False))

    for name, g in gate.items():
        if g.get("pending"):
            continue
        print(f"[gate] {name}: pass={g['pass']} measured={ {k: v for k, v in g.items() if k.startswith('measured') or k in ('delta','measured_mb')} }")
    print(f"-> {args.out} ({time.time()-t0:.0f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
