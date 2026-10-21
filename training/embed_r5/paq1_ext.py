#!/usr/bin/env python3
"""PA-Q1 reporting extension (prereg owner briefing 2026-10-22).

PURE-ADDITIVE reporting on top of the unchanged round-5 measurement
machinery (eval_surfaces_r5.evaluate_space). Measures nothing new:

  * the per-pair cross rank loop is a row-level mirror of the loop in
    audit_kd_teachers.evaluate_space (same vstack, same dot, same stable
    argsort, same 1-based rank of the correct text against 240
    same-language distractors + 1 correct);
  * the per-side mono loop mirrors the mono block verbatim (best
    same-language distractor cosine per gate side).

EVERY aggregation built here is hard-self-checked against the unchanged
evaluate_space aggregates (overall / by_query_lang / by_class rank stats,
mono en_sides / ru_sides) — a mismatch aborts the run BEFORE any report is
written. The gate numbers themselves keep coming from evaluate_space; this
module only splits the SAME ranks by class x direction and evaluates the
pre-registered PA-Q1 conjunction (G1..G5, owner briefing 2026-10-22):

  G1  llm class cross R@5 >= 0.90 in EACH direction separately
  G2  cross R@5 floors overall: real >= 0.90, twin >= 0.95, seed-dup >= 0.90
  G3  mono best-distractor median, |candidate - production| <= 0.005
      separately for the ru side and the en side
  G4  cross max_rank overall <= 80 (candidate)
  G5  no-regression: candidate cross R@5 overall >= production + 0.02

Direction convention (recorded in every output): direction = language of
the QUERY -> language of the CANDIDATE pool, e.g. "en->ru" = English query
text ranked against the Russian distractor pool + its Russian correct
counterpart. Mono sides follow the existing mechanics split (language of
the side text whose best same-language distractor is measured).

Nothing here touches embedding logic, pairs, distractors, normalisation or
thresholds of the ratified gates.
"""

from __future__ import annotations

import numpy as np

from training.embed_r5.eval_surfaces_r5 import rank_stats

DIRECTIONS = ("en->ru", "ru->en")
CLASSES = ("twin", "llm", "real", "seed-dup")

PAQ1_THRESHOLDS = {
    "g1_llm_cross_r5_each_direction": 0.90,
    "g2_real_cross_r5_overall": 0.90,
    "g2_twin_cross_r5_overall": 0.95,
    "g2_seed_dup_cross_r5_overall": 0.90,
    "g3_mono_median_abs_delta_per_side": 0.005,
    "g4_max_rank_overall": 80,
    "g5_noreg_min_gain_over_prod": 0.02,
}

FORM_NOTE = (
    "PA-Q1 (retrieval framing, prod-architect position; owner prereg 2026-10-22): "
    "retrieval_cross R@5/R@1/max_rank with candidates = 240 same-language distractors "
    "+ 1 correct; direction = query_lang->candidate_lang; G3 guard = mono best-"
    "distractor median per side language; verdict = AND(G1..G5). The cosine "
    "llm gate of rounds 5-7 is superseded per ArchCom 2026-10-20 (4/4)."
)


def _mirror_rows(vec: np.ndarray, surfaces: dict) -> tuple[list[dict], list[dict], np.ndarray, np.ndarray]:
    """Row-level mirrors of the cross and mono loops in evaluate_space.

    Ops are byte-identical to audit_kd_teachers.evaluate_space over the same
    embedded matrix: pool block = tail of the matrix after gate+burned (the
    evaluate_proxy layout), cands = [pool_of_candidate_lang; correct], stable
    argsort on negated sims, 1-based rank of the correct row.
    """
    g = surfaces["gate"]
    n_gate = len(g["gate_texts"])
    n_burned = len(surfaces["burned"]["texts"])
    pool_block = vec[n_gate + n_burned:]
    n_en = len(surfaces["pool"]["texts"]["en"])
    pool_vec = {"en": pool_block[:n_en], "ru": pool_block[n_en:]}

    gv = vec[:n_gate]
    sha_row = {s: i for i, s in enumerate(g["gate_order"])}

    cross_rows: list[dict] = []
    for i, s in enumerate(g["pair_sides"]):
        for qside, cside in (("src", "dst"), ("dst", "src")):
            q_sha = s[qside][0]
            a_sha, a_lang = s[cside]
            q_lang = s[qside][1]
            qv = gv[sha_row[q_sha]]
            av = gv[sha_row[a_sha]]
            cands = np.vstack([pool_vec[a_lang], av[None, :]])
            sims = cands @ qv
            order = np.argsort(-sims, kind="stable")
            rank = int(np.where(order == len(cands) - 1)[0][0]) + 1
            cross_rows.append({
                "pair": i, "orient": qside, "class": g["rows"][i]["source_class"],
                "query_lang": q_lang, "cand_lang": a_lang,
                "direction": f"{q_lang}->{a_lang}", "rank": rank,
            })

    mono_rows: list[dict] = []
    for i, s in enumerate(g["pair_sides"]):
        for side in ("src", "dst"):
            q_sha, q_lang = s[side]
            qv = gv[sha_row[q_sha]]
            sims = pool_vec[q_lang] @ qv
            mono_rows.append({
                "pair": i, "side": side, "side_lang": q_lang,
                "best_distractor_cos": float(sims.max()),
            })

    ranks = np.array([r["rank"] for r in cross_rows])
    langs = np.array([r["side_lang"] for r in mono_rows])
    return cross_rows, mono_rows, ranks, langs


def _mono_split(margins: np.ndarray, mask: np.ndarray) -> dict:
    """Identical formula to evaluate_space's mono_split."""
    return {
        "n": int(mask.sum()),
        "median_best_distractor_cos": round(float(np.median(margins[mask])), 4),
        "P10_best_distractor_cos": round(float(np.percentile(margins[mask], 10)), 4),
        "max_best_distractor_cos": round(float(margins[mask].max()), 4),
        "share_best_ge_085": round(float((margins[mask] >= 0.85).mean()), 4),
    }


def measure_per_pair(vec: np.ndarray, surfaces: dict, ev: dict, label: str) -> dict:
    """Per-pair mirrors + class x direction aggregation, hard-checked against
    the unchanged evaluate_space aggregates in ev. Raises SystemExit on any
    divergence (infrastructure failure — no report is written)."""
    cross_rows, mono_rows, ranks, langs = _mirror_rows(vec, surfaces)
    margins = np.array([r["best_distractor_cos"] for r in mono_rows])
    # -- self-check: aggregates must reproduce evaluate_space EXACTLY --
    checks = {
        "overall": ev["retrieval"]["cross"]["overall"],
        "by_query_lang.en": ev["retrieval"]["cross"]["by_query_lang"]["en"],
        "by_query_lang.ru": ev["retrieval"]["cross"]["by_query_lang"]["ru"],
    }
    mine = {
        "overall": rank_stats(ranks),
        "by_query_lang.en": rank_stats(ranks[[r["query_lang"] == "en" for r in cross_rows]]),
        "by_query_lang.ru": rank_stats(ranks[[r["query_lang"] == "ru" for r in cross_rows]]),
    }
    for c in CLASSES:
        checks[f"by_class.{c}"] = ev["retrieval"]["cross"]["by_class"][c]
        mine[f"by_class.{c}"] = rank_stats(ranks[[r["class"] == c for r in cross_rows]])
    for key, mask in (("en_sides", langs == "en"), ("ru_sides", langs == "ru")):
        checks[f"mono.{key}"] = ev["retrieval"]["mono"][key]
        mine[f"mono.{key}"] = _mono_split(margins, mask)
    for k, expected in checks.items():
        if mine[k] != expected:
            raise SystemExit(
                f"PAQ1 SELF-CHECK FAILED [{label}] {k}: mirror {mine[k]} != evaluate_space {expected}"
            )

    # -- class x direction aggregation (the reporting extension payload) --
    def xdir_stats(sel: list[dict]) -> dict:
        out = {}
        for d in DIRECTIONS:
            rs = np.array([r["rank"] for r in sel if r["direction"] == d])
            out[d] = rank_stats(rs) if rs.size else {"n": 0}
        return out

    class_x_direction = {c: xdir_stats([r for r in cross_rows if r["class"] == c]) for c in CLASSES}
    return {
        "label": label,
        "self_check": "pass (aggregates bit-identical to evaluate_space)",
        "cross_overall": rank_stats(ranks),
        "cross_by_direction": xdir_stats(cross_rows),
        "class_x_direction": class_x_direction,
        "mono_by_side": {f"{lang}_sides": _mono_split(margins, langs == lang)
                         for lang in ("en", "ru")},
        "_rows": {"cross": cross_rows, "mono": mono_rows},
    }


def paq1_gates(cand: dict, prod: dict) -> dict:
    """Evaluate the pre-registered G1..G5 conjunction from the measured blocks."""
    t = PAQ1_THRESHOLDS
    c_xd, c_bd = cand["class_x_direction"], cand["cross_by_direction"]

    g1 = {d: {"measured": c_xd["llm"][d]["R@5"],
              "threshold": t["g1_llm_cross_r5_each_direction"],
              "pass": bool(c_xd["llm"][d]["R@5"] >= t["g1_llm_cross_r5_each_direction"])}
          for d in DIRECTIONS}

    g2 = {}
    for cls, key in (("real", "g2_real_cross_r5_overall"),
                     ("twin", "g2_twin_cross_r5_overall"),
                     ("seed-dup", "g2_seed_dup_cross_r5_overall")):
        overall = rank_stats(np.array([r["rank"] for r in cand["_rows"]["cross"]
                                       if r["class"] == cls]))
        g2[cls] = {"measured": overall["R@5"], "n": overall["n"],
                   "threshold": t[key], "pass": bool(overall["R@5"] >= t[key])}

    g3 = {}
    for side in ("en_sides", "ru_sides"):
        cval = cand["mono_by_side"][side]["median_best_distractor_cos"]
        pval = prod["mono_by_side"][side]["median_best_distractor_cos"]
        delta = round(cval - pval, 4)
        g3[side] = {"candidate": cval, "production": pval, "delta": delta,
                    "threshold": t["g3_mono_median_abs_delta_per_side"],
                    "pass": bool(abs(delta) <= t["g3_mono_median_abs_delta_per_side"])}

    g4 = {"measured": cand["cross_overall"]["max_rank"],
          "per_direction": {d: c_bd[d]["max_rank"] for d in DIRECTIONS},
          "threshold": t["g4_max_rank_overall"],
          "pass": bool(cand["cross_overall"]["max_rank"] <= t["g4_max_rank_overall"])}

    c_total, p_total = cand["cross_overall"]["R@5"], prod["cross_overall"]["R@5"]
    gain = round(c_total - p_total, 4)
    g5 = {"candidate_total_r5": c_total, "production_total_r5": p_total, "gain": gain,
          "threshold": t["g5_noreg_min_gain_over_prod"],
          "pass": bool(gain >= t["g5_noreg_min_gain_over_prod"])}

    gates = {"G1_llm_cross_r5_each_direction": g1, "G2_class_floors_overall": g2,
             "G3_mono_median_delta_per_side": g3, "G4_max_rank_overall": g4,
             "G5_no_regression_total_r5": g5}
    verdict = "ADOPT" if all(
        bool(sub["pass"])
        for blk in gates.values()
        for sub in (blk.values() if all(isinstance(v, dict) for v in blk.values()) else [blk])
    ) else "REJECT"
    return {"gates": gates, "verdict": verdict}
