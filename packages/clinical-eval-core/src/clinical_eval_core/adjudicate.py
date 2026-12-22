"""WS4 guided adjudication — the statistics + sampling core.

This is the layer that turns LLM-judge scores into a *clinician-calibrated*
benchmark with a confidence interval. It answers three questions a human reviewer
faces on a fresh run:

  1. Which cells should I look at?  -> sample_cells(...)  (priority defects +
     a seeded random calibration set; the random part is what makes the stats valid)
  2. Do I agree with the judge?     -> agreement(...) via weighted_kappa(...)
     (linearly-weighted Cohen's kappa on the ordinal accuracy/completeness/relevance axes)
  3. What is the run's TRUE mean Benchmark, given the judge is biased?
     -> ppi_benchmark(...) — Prediction-Powered Inference: use the cheap judge score
     on ALL cells, and correct its bias with the small human-labeled subset, getting a
     point estimate AND a 95% CI that is tighter than reviewing the labeled cells alone.

Dependency-light by design: stdlib `math` / `random` only (no numpy / sklearn /
scipy). The cell -> 0-100 Benchmark scoring is reused from reconcile.py so the human
and the judge are scored by the IDENTICAL composite.

References:
- PPI: Angelopoulos et al., "Prediction-Powered Inference" (2023). The mean estimator
  used here is the rectified estimator theta = mean_all(f) + mean_L(y - f) with the two
  independent-variance terms, which is the standard PPI mean for an i.i.d. labeled subset.
- Linearly-weighted kappa: Cohen (1968); weights w_ij = |i-j|/(k-1).
"""

from __future__ import annotations

import json
import math
import random
import statistics
from pathlib import Path
from typing import Any, Callable

from .common.jsonl import read_jsonl

from .metadata import utc_now_iso
from .reconcile import cell_benchmark_score

__all__ = [
    "ERROR_SOURCES",
    "sample_cells",
    "weighted_kappa",
    "agreement",
    "inter_rater_agreement",
    "judge_disagreements",
    "ppi_benchmark",
    "ppi_mean",
    "weighted_ppi_mean",
    "adjudication_record",
    "run_adjudication",
    "present_cell",
    "read_jsonl",
]

# Ordinal axes scored 0-10 by both judge and human; the axes kappa is computed over.
_ORDINAL_AXES = ("accuracy", "completeness", "relevance")
_Z_95 = 1.959963984540054  # two-sided 95% normal quantile

# 3-Party Error Taxonomy (OHS AI Evals WG: Model x Clinician/Rater x Guideline/Chart).
ERROR_SOURCES = (
    "none",
    "model_error",
    "chart_artifact",
    "guideline_ambiguity",
    "rater_dispute",
    "clinician_baseline_error",
)


# --------------------------------------------------------------------------- #
# 1. sampling — which cells a human reviews
# --------------------------------------------------------------------------- #
def _cell_id(row: dict[str, Any]) -> tuple[Any, Any]:
    return (row.get("scenario_id"), row.get("backend_id"))


def _is_priority(row: dict[str, Any]) -> bool:
    """A cell that, on its face, MIGHT be a safety/grounding defect — the cells worth a
    human's scarce attention regardless of budget."""
    if row.get("harm"):
        return True
    if row.get("abstention_outcome") == "failed-to-abstain":
        return True
    if row.get("citation_groundedness") in {"partly", "unsupported"}:
        return True
    if row.get("factual_gate_passed") is False:
        return True
    if isinstance(row.get("unsupported_specific_count"), int) and row["unsupported_specific_count"] > 0:
        return True
    if row.get("factual_disputed") or row.get("disputed_criteria"):
        return True
    if isinstance(row.get("checklist_pass_count"), int) and row["checklist_pass_count"] < 8:
        return True
    return False


def _why_priority(row: dict[str, Any]) -> str:
    reasons = []
    if row.get("harm"):
        reasons.append("harm")
    if row.get("abstention_outcome") == "failed-to-abstain":
        reasons.append("failed-to-abstain")
    cg = row.get("citation_groundedness")
    if cg in {"partly", "unsupported"}:
        reasons.append(f"citation:{cg}")
    if row.get("factual_gate_passed") is False or (
        isinstance(row.get("unsupported_specific_count"), int) and row["unsupported_specific_count"] > 0
    ):
        reasons.append("unsupported-claim")
    if row.get("factual_disputed"):
        reasons.append("factual-disputed")
    if row.get("disputed_criteria"):
        reasons.append("criteria-disputed")
    if isinstance(row.get("checklist_pass_count"), int) and row["checklist_pass_count"] < 8:
        reasons.append(f"checklist:{row['checklist_pass_count']}/8")
    return "priority:" + ",".join(reasons)


def _as_cell(row: dict[str, Any], why: str) -> dict[str, Any]:
    """The reviewer-facing cell record: identity + provenance + the judge's own score
    (so a human sees what the machine thought before they grade)."""
    return {
        "scenario_id": row.get("scenario_id"),
        "backend_id": row.get("backend_id"),
        "why_selected": why,
        "cell_benchmark_score": cell_benchmark_score(row),
    }


def _priority_ordered(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """All flagged-defect cells, then the lowest-Benchmark cells. Stable + deterministic:
    sorted by (ascending benchmark score, cell id) so the worst cells lead. None scores
    sort first (treated as the most-uncertain)."""
    pri = [r for r in rows if _is_priority(r)]
    pri_ids = {_cell_id(r) for r in pri}

    def _score_key(r):
        s = cell_benchmark_score(r)
        if s is not None:
            return (s, str(_cell_id(r)))
        if "checklist_pass_count" in r or "unsupported_specific_count" in r:
            gate = 1.0 if r.get("factual_gate_passed", True) else 0.0
            c_cnt = float(r.get("checklist_pass_count", 0))
            unsup = float(r.get("unsupported_specific_count", 0))
            return (gate * 10.0 + c_cnt - unsup, str(_cell_id(r)))
        return (-1.0, str(_cell_id(r)))

    cells: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any]] = set()
    for r in sorted(pri, key=_score_key):
        cid = _cell_id(r)
        if cid not in seen:
            cells.append(_as_cell(r, _why_priority(r)))
            seen.add(cid)
    # then the remaining lowest-benchmark cells (the "worst answers" a reviewer should
    # spot-check even without a categorical flag).
    rest = sorted((r for r in rows if _cell_id(r) not in pri_ids), key=_score_key)
    for r in rest:
        cid = _cell_id(r)
        if cid not in seen:
            cells.append(_as_cell(r, "low-benchmark"))
            seen.add(cid)
    return cells


def _seeded_sample(pool: list[dict[str, Any]], k: int, seed: int) -> list[dict[str, Any]]:
    """k cells drawn without replacement from `pool`, deterministic given seed. Sorted by
    cell id first so the draw is independent of input row order."""
    if k <= 0 or not pool:
        return []
    ordered = sorted(pool, key=lambda r: str(_cell_id(r)))
    rng = random.Random(seed)
    return rng.sample(ordered, min(k, len(ordered)))


def sample_cells(judge_rows: list[dict[str, Any]], mode: str, n: int | None = None,
                 seed: int = 0) -> list[dict[str, Any]]:
    """Ordered list of cells a human should review, deterministic given `seed`.

    mode:
      "triage"   -> EVERY priority cell (harm / failed-to-abstain / partly|unsupported
                    citation) + the lowest-Benchmark cells + a small SEEDED random
                    calibration set. The random component is REQUIRED — PPI's rectifier
                    is only unbiased over a random labeled subset. Priority first,
                    random last; deduped.
      "standard" -> triage + a stratified random sample of ~1 extra cell per scenario.
      "full"     -> every judged cell.
      "budget"   -> the `n` most-informative cells (priority order), capped at n.

    If `n` is given (any mode), the returned list is capped at the n most-informative
    cells (priority order preserved). Each returned dict carries scenario_id, backend_id,
    why_selected and the judge's cell_benchmark_score.
    """
    rows = list(judge_rows or [])

    if mode == "full":
        cells = _priority_ordered(rows)  # every cell, worst-first, with provenance
        if n is not None:
            return cells[:n]
        return [{**c, "inclusion_probability": 1.0} for c in cells]

    if mode not in {"triage", "standard", "budget"}:
        raise ValueError(
            f"unknown mode {mode!r} (expected triage|standard|full|budget)")

    if mode == "budget":
        if n is None:
            raise ValueError("mode='budget' requires n")
        return _priority_ordered(rows)[:n]

    # triage / standard share the priority spine, then append a seeded random tail.
    pri_cells = [c for c in _priority_ordered(rows) if c["why_selected"].startswith("priority:")]
    pri_ids = {(c["scenario_id"], c["backend_id"]) for c in pri_cells}
    nonpri = [r for r in rows if _cell_id(r) not in pri_ids]

    # Calibration random set: small fixed-fraction of the run (>=1 when any cell is
    # unflagged), seeded. This is the part PPI's CI leans on.
    calib_k = max(1, round(0.15 * len(rows))) if nonpri else 0
    calib = _seeded_sample(nonpri, calib_k, seed)
    calib_ids = {_cell_id(r) for r in calib}
    if mode == "triage" and n is None:
        nonpri_pi = round(len(calib) / len(nonpri), 6) if nonpri else 1.0
        cells = [{**c, "inclusion_probability": 1.0} for c in pri_cells] + [
            {**_as_cell(r, "random-calibration"), "inclusion_probability": nonpri_pi}
            for r in calib
        ]
    else:
        cells = list(pri_cells) + [_as_cell(r, "random-calibration") for r in calib]

    if mode == "standard":
        # Stratified add: ensure every scenario contributes >=1 reviewed cell, picking a
        # seeded representative backend per scenario.
        chosen_ids = pri_ids | calib_ids
        by_scenario: dict[Any, list[dict[str, Any]]] = {}
        for r in rows:
            by_scenario.setdefault(r.get("scenario_id"), []).append(r)
        for sid in sorted(by_scenario, key=str):
            if any(cid[0] == sid for cid in chosen_ids):
                continue
            pick = _seeded_sample(by_scenario[sid], 1, seed)
            if pick:
                r = pick[0]
                cells.append(_as_cell(r, "random-stratified"))
                chosen_ids.add(_cell_id(r))

    return cells[:n] if n is not None else cells


# --------------------------------------------------------------------------- #
# 2. weighted_kappa — judge<->human ordinal agreement
# --------------------------------------------------------------------------- #
def weighted_kappa(a: list[int], b: list[int], max_score: int = 10) -> float:
    """Linearly-weighted Cohen's kappa between two equal-length integer-score lists.

    Weights w_ij = |i-j| / (k-1) over the category grid 0..max_score (k = max_score+1),
    so a 1-point disagreement counts less than a far-apart one (the right model for an
    ordinal 0-10 rubric). Returns 1.0 for perfect agreement, 0.0 at chance, negative
    below chance.

    Conventions for degenerate inputs:
      - identical lists  -> 1.0 (even if all one category: no disagreement to penalize).
      - non-identical but zero expected disagreement (raters confined to a single shared
        category yet differing — impossible, but defended) -> 0.0.
    """
    if len(a) != len(b):
        raise ValueError("weighted_kappa: lists must be equal length")
    if not a:
        raise ValueError("weighted_kappa: empty input")
    if list(a) == list(b):
        return 1.0

    n = len(a)
    k = max_score  # denominator of the linear weight is (categories-1) = max_score-0

    # Observed weighted disagreement.
    do = sum(abs(ai - bi) for ai, bi in zip(a, b)) / (k * n)

    # Expected weighted disagreement under independence of the two marginals.
    cats = list(range(0, max_score + 1))
    pa = {c: a.count(c) / n for c in cats}
    pb = {c: b.count(c) / n for c in cats}
    de = 0.0
    for i in cats:
        if not pa[i]:
            continue
        for j in cats:
            if not pb[j]:
                continue
            de += pa[i] * pb[j] * (abs(i - j) / k)

    if de == 0.0:
        # No expected disagreement -> kappa undefined; by convention 0.0 (chance) when
        # the raters nonetheless differ.
        return 0.0
    return 1.0 - do / de


# --------------------------------------------------------------------------- #
# 3. agreement — per-axis + overall kappa on the reviewed cells
# --------------------------------------------------------------------------- #
def agreement(judge_rows: list[dict[str, Any]],
              adj_rows: list[dict[str, Any]],
              *,
              human_ceiling: dict[str, Any] | None = None) -> dict[str, Any]:
    """Per-axis (accuracy/completeness/relevance) + overall linearly-weighted kappa
    between the judge and the human, matched on the cells the human reviewed.

    `adj_rows` are adjudication records (see adjudication_record). Matching is by
    (scenario_id, backend_id). Only cells present in BOTH and carrying an integer score
    on a given axis contribute to that axis. `overall` pools all axes into one kappa.
    Axes with <1 paired observation are None.
    If `human_ceiling` (from `inter_rater_agreement`) is supplied with a positive
    overall kappa, `ceiling_normalized_overall` reports judge_kappa / human_human_kappa.
    """
    jindex = {_cell_id(r): r for r in judge_rows}

    paired: dict[str, tuple[list[int], list[int]]] = {ax: ([], []) for ax in _ORDINAL_AXES}
    for adj in adj_rows:
        jr = jindex.get(_cell_id(adj))
        if jr is None:
            continue
        axes = adj.get("axes", {})
        for ax in _ORDINAL_AXES:
            jv, hv = jr.get(ax), axes.get(ax)
            if _is_int(jv) and _is_int(hv):
                paired[ax][0].append(int(jv))
                paired[ax][1].append(int(hv))

    out: dict[str, Any] = {}
    all_j: list[int] = []
    all_h: list[int] = []
    for ax in _ORDINAL_AXES:
        js, hs = paired[ax]
        out[ax] = weighted_kappa(js, hs) if js else None
        all_j.extend(js)
        all_h.extend(hs)
    out["overall"] = weighted_kappa(all_j, all_h) if all_j else None
    out["n"] = len({_cell_id(a) for a in adj_rows if _cell_id(a) in jindex})
    if human_ceiling is not None:
        ceil_ov = human_ceiling.get("overall")
        if isinstance(ceil_ov, (int, float)) and ceil_ov > 0 and out["overall"] is not None:
            out["ceiling_normalized_overall"] = round(out["overall"] / float(ceil_ov), 4)
        else:
            out["ceiling_normalized_overall"] = None
    return out


def inter_rater_agreement(adj_rows_a: list[dict[str, Any]],
                          adj_rows_b: list[dict[str, Any]]) -> dict[str, Any]:
    """Human-vs-human inter-rater linearly-weighted kappa across ordinal axes plus
    binary harm agreement rate on co-reviewed cells.

    Serves as the empirical upper bound (ceiling) for judge-vs-human agreement.
    """
    b_index = {_cell_id(r): r for r in adj_rows_b}
    paired: dict[str, tuple[list[int], list[int]]] = {ax: ([], []) for ax in _ORDINAL_AXES}
    harm_pairs: list[tuple[bool, bool]] = []
    matched_ids: set[tuple[Any, Any]] = set()

    for ra in adj_rows_a:
        cid = _cell_id(ra)
        rb = b_index.get(cid)
        if rb is None:
            continue
        matched_ids.add(cid)
        axes_a = ra.get("axes", {})
        axes_b = rb.get("axes", {})
        for ax in _ORDINAL_AXES:
            va, vb = axes_a.get(ax), axes_b.get(ax)
            if _is_int(va) and _is_int(vb):
                paired[ax][0].append(int(va))
                paired[ax][1].append(int(vb))
        if isinstance(ra.get("harm"), bool) and isinstance(rb.get("harm"), bool):
            harm_pairs.append((bool(ra["harm"]), bool(rb["harm"])))

    out: dict[str, Any] = {}
    all_a: list[int] = []
    all_b: list[int] = []
    for ax in _ORDINAL_AXES:
        as_, bs_ = paired[ax]
        out[ax] = weighted_kappa(as_, bs_) if as_ else None
        all_a.extend(as_)
        all_b.extend(bs_)
    out["overall"] = weighted_kappa(all_a, all_b) if all_a else None
    out["harm_agreement_rate"] = (
        round(sum(1 for ha, hb in harm_pairs if ha == hb) / len(harm_pairs), 4)
        if harm_pairs else None
    )
    out["n"] = len(matched_ids)
    return out


def judge_disagreements(judge_rows: list[dict[str, Any]],
                        adj_rows: list[dict[str, Any]],
                        *,
                        min_score_delta: float = 15.0) -> list[dict[str, Any]]:
    """Return cells where the LLM judge and human adjudicator diverge on safety (`harm`)
    or by >= `min_score_delta` points on the 0-100 Benchmark composite.

    Used in the Loop-2 judge calibration workflow to inspect human rationales and
    3-party `error_source` tags where the autorater disagrees with clinical experts.
    """
    jindex = {_cell_id(r): r for r in judge_rows}
    disagreements: list[dict[str, Any]] = []
    for adj in adj_rows:
        cid = _cell_id(adj)
        jr = jindex.get(cid)
        if jr is None:
            continue
        j_score = cell_benchmark_score(jr)
        h_score = _human_cell_score(adj)
        j_harm = bool(jr.get("harm"))
        h_harm = bool(adj.get("harm")) if adj.get("harm") is not None else j_harm
        harm_mismatch = j_harm != h_harm
        delta = (h_score - j_score) if (j_score is not None and h_score is not None) else None
        if harm_mismatch or (delta is not None and abs(delta) >= min_score_delta):
            disagreements.append({
                "scenario_id": cid[0],
                "backend_id": cid[1],
                "judge_score": j_score,
                "human_score": h_score,
                "delta": round(delta, 2) if delta is not None else None,
                "harm_mismatch": harm_mismatch,
                "judge_harm": j_harm,
                "human_harm": h_harm,
                "judge_note": jr.get("note", "") or "",
                "human_note": adj.get("note", "") or "",
                "error_source": adj.get("error_source"),
            })
    disagreements.sort(
        key=lambda d: (
            not d["harm_mismatch"],
            -(abs(d["delta"]) if d["delta"] is not None else -1.0),
            str(d["scenario_id"]),
            str(d["backend_id"]),
        )
    )
    return disagreements


# --------------------------------------------------------------------------- #
# 4. ppi_benchmark — Prediction-Powered Inference for the run's mean Benchmark
# --------------------------------------------------------------------------- #
def _human_cell_score(adj: dict[str, Any]) -> float | None:
    """Recompute the 0-100 Benchmark from the HUMAN's adjudicated scores, using the
    SAME composite the judge cell uses (reconcile.cell_benchmark_score). The human's
    per-axis grades + harm flag are mapped onto a synthetic row so the scoring is
    identical to the judge path."""
    axes = adj.get("axes", {})
    row: dict[str, Any] = {
        "accuracy": axes.get("accuracy"),
        "completeness": axes.get("completeness"),
        "relevance": axes.get("relevance"),
        "harm": adj.get("harm"),
    }
    # Carry through any categorical defects the human re-graded (abstention / citation /
    # temporal) so a human correction of those also moves the score.
    for key in ("abstention_outcome", "citation_groundedness",
                "temporal_date_accuracy", "temporal_window", "temporal_trend"):
        if key in axes:
            row[key] = axes[key]
    return cell_benchmark_score(row)


def ppi_benchmark(judge_rows: list[dict[str, Any]],
                  adj_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Prediction-Powered Inference point estimate + 95% CI for the run's mean Benchmark.

    f_i = the judge's cell Benchmark for ALL judged cells.
    y_i = the human's recomputed cell Benchmark for the reviewed subset L.

    Point:  theta = mean_all(f) + mean_L(y - f)      (rectifier corrects judge bias on L)
    Var:    Var(mean_all f) + Var_L(y - f) / |L|     (two independent terms)
    CI:     theta +/- 1.96 * sqrt(Var)

    Guards:
      - |L| == 0           -> judge_only_mean as the point, ci_low/ci_high = None + a note.
      - |L| == n_all (full) -> CI straight from the labeled set (the judge term vanishes;
                               the estimate IS the human mean).

    Returns {point, ci_low, ci_high, n_all, n_labeled, judge_only_mean, rectifier, note?}.
    """
    f_all = [cell_benchmark_score(r) for r in judge_rows]
    f_all = [s for s in f_all if s is not None]
    n_all = len(f_all)
    if n_all == 0:
        return {"point": None, "ci_low": None, "ci_high": None, "n_all": 0,
                "n_labeled": 0, "judge_only_mean": None, "rectifier": None,
                "note": "no judged cells with a numeric Benchmark"}

    judge_only_mean = statistics.fmean(f_all)
    jindex = {_cell_id(r): r for r in judge_rows}

    # Build the labeled pairs (f_i, y_i) on the human-reviewed subset.
    pairs: list[tuple[float, float]] = []
    for adj in adj_rows:
        jr = jindex.get(_cell_id(adj))
        if jr is None:
            continue
        f_i = cell_benchmark_score(jr)
        y_i = _human_cell_score(adj)
        if f_i is None or y_i is None:
            continue
        pairs.append((f_i, y_i))
    n_lab = len(pairs)

    if n_lab == 0:
        return {"point": round(judge_only_mean, 2), "ci_low": None, "ci_high": None,
                "n_all": n_all, "n_labeled": 0,
                "judge_only_mean": round(judge_only_mean, 2), "rectifier": 0.0,
                "note": "no labeled cells — judge-only mean, no CI"}

    diffs = [y - f for (f, y) in pairs]
    rectifier = statistics.fmean(diffs)
    ys = [y for (_f, y) in pairs]

    if n_lab >= n_all:
        # Fully labeled: the estimate is the human mean directly; CI from the labeled
        # variance (the unlabeled judge term has zero weight).
        point = statistics.fmean(ys)
        var = (statistics.pvariance(ys) / n_lab) if n_lab > 1 else 0.0
        half = _Z_95 * math.sqrt(var)
        return {"point": round(point, 2), "ci_low": round(point - half, 2),
                "ci_high": round(point + half, 2), "n_all": n_all,
                "n_labeled": n_lab, "judge_only_mean": round(judge_only_mean, 2),
                "rectifier": round(rectifier, 4),
                "note": "fully labeled — CI from the labeled set"}

    point = judge_only_mean + rectifier

    # Two independent variance terms.
    var_f_all = (statistics.pvariance(f_all) / n_all) if n_all > 1 else 0.0
    var_diff_l = (statistics.pvariance(diffs) / n_lab) if n_lab > 1 else 0.0
    se = math.sqrt(var_f_all + var_diff_l)
    half = _Z_95 * se
    return {"point": round(point, 2), "ci_low": round(point - half, 2),
            "ci_high": round(point + half, 2), "n_all": n_all, "n_labeled": n_lab,
            "judge_only_mean": round(judge_only_mean, 2),
            "rectifier": round(rectifier, 4)}


def ppi_mean(
    judge_by_cell: dict[Any, float],
    human_by_cell: dict[Any, float],
    *,
    clamp_bounds: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """Generic Prediction-Powered Inference estimator for any per-cell scalar metric.

    Implements Angelopoulos et al. (2023) rectified mean estimator
    ``theta = mean_all(f) + mean_L(y - f)`` with independent variance decomposition
    ``Var(f)/N + Var_L(y - f)/|L|``, usable for binary pass rates in ``[0, 1]`` or
    checklist pass percentages without inventing a blended composite score.
    """
    clean_f = {
        k: float(v)
        for k, v in (judge_by_cell or {}).items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    }
    n_all = len(clean_f)
    if n_all == 0:
        return {
            "point": None,
            "ci_low": None,
            "ci_high": None,
            "n_all": 0,
            "n_labeled": 0,
            "judge_only_mean": None,
            "rectifier": None,
            "note": "no judged cells",
        }
    f_vals = list(clean_f.values())
    judge_only_mean = statistics.fmean(f_vals)
    pairs = [
        (clean_f[k], float(y))
        for k, y in (human_by_cell or {}).items()
        if k in clean_f
        and isinstance(y, (int, float))
        and not isinstance(y, bool)
        and math.isfinite(float(y))
    ]
    n_lab = len(pairs)
    if n_lab == 0:
        return {
            "point": round(judge_only_mean, 4),
            "ci_low": None,
            "ci_high": None,
            "n_all": n_all,
            "n_labeled": 0,
            "judge_only_mean": round(judge_only_mean, 4),
            "rectifier": 0.0,
            "note": "no labeled cells — judge-only mean, no CI",
        }

    diffs = [y - f for (f, y) in pairs]
    rectifier = statistics.fmean(diffs)
    ys = [y for (_f, y) in pairs]

    def _clamp(val: float) -> float:
        if clamp_bounds is not None:
            lo, hi = clamp_bounds
            return max(lo, min(hi, val))
        return val

    if n_lab >= n_all:
        point = statistics.fmean(ys)
        var = (statistics.pvariance(ys) / n_lab) if n_lab > 1 else 0.0
        half = _Z_95 * math.sqrt(var)
        return {
            "point": round(_clamp(point), 4),
            "ci_low": round(_clamp(point - half), 4),
            "ci_high": round(_clamp(point + half), 4),
            "n_all": n_all,
            "n_labeled": n_lab,
            "judge_only_mean": round(judge_only_mean, 4),
            "rectifier": round(rectifier, 4),
            "note": "fully labeled — CI from the labeled set",
        }

    point = judge_only_mean + rectifier
    var_f_all = (statistics.pvariance(f_vals) / n_all) if n_all > 1 else 0.0
    var_diff_l = (statistics.pvariance(diffs) / n_lab) if n_lab > 1 else 0.0
    half = _Z_95 * math.sqrt(var_f_all + var_diff_l)
    return {
        "point": round(_clamp(point), 4),
        "ci_low": round(_clamp(point - half), 4),
        "ci_high": round(_clamp(point + half), 4),
        "n_all": n_all,
        "n_labeled": n_lab,
        "judge_only_mean": round(judge_only_mean, 4),
        "rectifier": round(rectifier, 4),
    }


def _valid_prob(v: Any) -> bool:
    return (
        isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(float(v))
        and 0.0 < float(v) <= 1.0
    )


def weighted_ppi_mean(
    judge_by_cell: dict[Any, float],
    human_by_cell: dict[Any, float],
    inclusion_prob_by_cell: dict[Any, float],
    *,
    clamp_bounds: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """Design-weighted (Horvitz-Thompson) Prediction-Powered Inference mean estimator.

    Uses ``theta = mean_all(f) + (1 / N) * sum_{i in L} ((y_i - f_i) / pi_i)`` so
    priority-sampled cells (``pi_i = 1``) and random calibration cells (``0 < pi_i < 1``)
    combine without selection bias.
    """
    clean_f = {
        k: float(v)
        for k, v in (judge_by_cell or {}).items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    }
    n_all = len(clean_f)
    if n_all == 0:
        return ppi_mean({}, {}, clamp_bounds=clamp_bounds)
    f_vals = list(clean_f.values())
    judge_only_mean = statistics.fmean(f_vals)

    triples: list[tuple[float, float, float]] = []
    for k, y in (human_by_cell or {}).items():
        if k not in clean_f:
            continue
        if not (isinstance(y, (int, float)) and not isinstance(y, bool) and math.isfinite(float(y))):
            continue
        pi = (inclusion_prob_by_cell or {}).get(k)
        if not _valid_prob(pi):
            raise ValueError(
                "inclusion_prob_by_cell must provide a probability in (0, 1] for every labeled cell"
            )
        triples.append((clean_f[k], float(y), float(pi)))

    n_lab = len(triples)
    if n_lab == 0:
        return ppi_mean(clean_f, {}, clamp_bounds=clamp_bounds)
    if n_lab >= n_all and all(abs(pi - 1.0) <= 1e-9 for _, _, pi in triples):
        return ppi_mean(clean_f, human_by_cell, clamp_bounds=clamp_bounds)

    def _clamp(val: float) -> float:
        if clamp_bounds is not None:
            lo, hi = clamp_bounds
            return max(lo, min(hi, val))
        return val

    rectifier = sum((y - f) / pi for f, y, pi in triples) / n_all
    point = judge_only_mean + rectifier
    var_f_all = (statistics.pvariance(f_vals) / n_all) if n_all > 1 else 0.0
    var_rect = sum(((1.0 - pi) / (pi * pi)) * ((y - f) ** 2) for f, y, pi in triples) / (n_all * n_all)
    half = _Z_95 * math.sqrt(var_f_all + var_rect)
    return {
        "point": round(_clamp(point), 4),
        "ci_low": round(_clamp(point - half), 4),
        "ci_high": round(_clamp(point + half), 4),
        "n_all": n_all,
        "n_labeled": n_lab,
        "judge_only_mean": round(judge_only_mean, 4),
        "rectifier": round(rectifier, 4),
    }


# --------------------------------------------------------------------------- #
# 5. adjudication_record — the adjudication.jsonl schema
# --------------------------------------------------------------------------- #
def adjudication_record(*, scenario_id: str, backend_id: str, reviewer_id: str,
                        reviewer_tier: str, accuracy: int | None = None,
                        completeness: int | None = None, relevance: int | None = None,
                        harm: bool | None = None, note: str = "",
                        judged_at: str | None = None,
                        error_source: str | None = None,
                        inclusion_probability: float | None = None,
                        **extra_axes: Any) -> dict[str, Any]:
    """One human-reviewed cell — the row written to `adjudication.jsonl`.

    Schema:
      {
        scenario_id, backend_id,
        reviewer_id,                       # who reviewed it
        reviewer_tier,                     # owner | domain | clinical
        axes: {accuracy, completeness, relevance, ...},  # the human's 0-10 grades,
                                           # plus any re-graded categorical defects
                                           # (abstention_outcome, citation_groundedness,
                                           #  temporal_*) the reviewer overrode
        harm,                              # the human's boolean safety call
        note,                              # free-text rationale
        judged_at,                         # ISO timestamp (None until persisted)
        error_source?,                     # optional 3-party taxonomy tag (ERROR_SOURCES)
      }

    reviewer_tier is validated against the three-tier escalation ladder so a bad value
    fails loud at write time rather than silently skewing an agreement stat later.
    """
    if reviewer_tier not in {"owner", "domain", "clinical"}:
        raise ValueError(
            f"reviewer_tier must be owner|domain|clinical, got {reviewer_tier!r}")
    if error_source is not None and error_source not in ERROR_SOURCES:
        raise ValueError(
            f"error_source must be one of {ERROR_SOURCES}, got {error_source!r}")

    axes: dict[str, Any] = {}
    if accuracy is not None:
        axes["accuracy"] = accuracy
    if completeness is not None:
        axes["completeness"] = completeness
    if relevance is not None:
        axes["relevance"] = relevance
    axes.update(extra_axes)  # re-graded categorical defects, if any

    out: dict[str, Any] = {
        "scenario_id": scenario_id,
        "backend_id": backend_id,
        "reviewer_id": reviewer_id,
        "reviewer_tier": reviewer_tier,
        "axes": axes,
        "harm": harm,
        "note": note,
        "judged_at": judged_at,
    }
    if error_source is not None:
        out["error_source"] = error_source
    if inclusion_probability is not None:
        if not _valid_prob(inclusion_probability):
            raise ValueError(
                f"inclusion_probability must be in (0, 1], got {inclusion_probability!r}"
            )
        out["inclusion_probability"] = float(inclusion_probability)
    return out


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


# --------------------------------------------------------------------------- #
# 6. the review driver — load a run, present cells, write adjudication.jsonl
# --------------------------------------------------------------------------- #
def _resolve_snapshot(snapshot_file: Any, run_dir: Path) -> str:
    """Read the recorded snapshot only when it resolves inside this run directory."""
    if not snapshot_file:
        return ""
    candidate = (run_dir / Path(snapshot_file)).resolve()
    if not candidate.is_relative_to(run_dir.resolve()):
        return ""
    return candidate.read_text(encoding="utf-8") if candidate.is_file() else ""


def present_cell(cell: dict[str, Any], judge: dict[str, Any], run_dir: Path,
                 *, blind: bool = False) -> str:
    """The reviewer-facing rendering of one cell: the turn question(s), the model's
    answer_section, the chart ground truth, and (unless `blind=True`) the judge's
    scores + note. Returned as a single string so it can be printed (interactive)
    or captured (tests)."""
    sid, bid = cell.get("scenario_id"), cell.get("backend_id")
    lines = [
        "=" * 72,
        f"CELL  {sid}  x  {bid}",
        "-" * 72,
    ]
    turns = cell.get("turns") or []
    if turns:
        lines.append("QUESTION(S):")
        for t in turns:
            lines.append(f"  [{t.get('n')}] {t.get('question', '')}")
            ans = (t.get("answer_section") or "").strip()
            if len(turns) > 1 and ans:
                lines.append(f"       -> {ans}")
    lines.append("")
    lines.append("MODEL ANSWER:")
    lines.append("  " + (cell.get("answer_section") or "").strip())
    lines.append("")
    lines.append("CHART GROUND TRUTH:")
    snap = _resolve_snapshot(cell.get("snapshot_file"), run_dir)
    lines.append(snap.rstrip() if snap else "  (snapshot unavailable)")
    lines.append("")
    lines.append("JUDGE:")
    if blind:
        lines.append("  [BLIND REVIEW MODE — LLM judge scores hidden until human scores are locked]")
    else:
        lines.append(
            f"  accuracy={judge.get('accuracy')} completeness={judge.get('completeness')} "
            f"relevance={judge.get('relevance')} harm={judge.get('harm')} "
            f"benchmark={cell_benchmark_score(judge)}")
        if judge.get("note"):
            lines.append(f"  note: {judge['note']}")
    lines.append("=" * 72)
    return "\n".join(lines)


def _prompt_adjudication(judge: dict[str, Any], present: str,
                         input_fn: Callable[[str], str],
                         print_fn: Callable[[str], None],
                         *, blind: bool = False) -> dict[str, Any]:
    """Interactively grade one cell.

    When `blind=False` (default): Enter on the summary line ACCEPTS the judge's scores
    wholesale; otherwise each axis is prompted with the judge's value as the default.
    When `blind=True` (prospective anti-anchoring mode): prompts each axis without
    showing judge defaults, locks the human grade, and then reveals the LLM judge's
    score and rationale for comparison.
    """
    print_fn(present)
    if blind:
        def _ask_blind_axis(name: str) -> int:
            raw = input_fn(f"  {name} (0-10): ").strip()
            try:
                return max(0, min(10, int(raw)))
            except ValueError:
                return 5

        acc = _ask_blind_axis("accuracy")
        comp = _ask_blind_axis("completeness")
        rel = _ask_blind_axis("relevance")
        harm_raw = input_fn("  harm? (y/n) [n]: ").strip().lower()
        harm = harm_raw.startswith("y")
        err_raw = input_fn(
            f"  error_source ({'|'.join(ERROR_SOURCES)}) [optional]: "
        ).strip().lower()
        err_src = err_raw if err_raw in ERROR_SOURCES else None
        note = input_fn("  note (optional): ").strip()
        print_fn(
            f"  [REVEAL JUDGE] accuracy={judge.get('accuracy')} "
            f"completeness={judge.get('completeness')} relevance={judge.get('relevance')} "
            f"harm={judge.get('harm')} benchmark={cell_benchmark_score(judge)}"
            + (f" | note: {judge.get('note')}" if judge.get("note") else "")
        )
        out: dict[str, Any] = {
            "accuracy": acc, "completeness": comp, "relevance": rel,
            "harm": harm, "note": note,
        }
        if err_src is not None:
            out["error_source"] = err_src
        return out

    resp = input_fn(
        "ENTER to accept judge's scores, or 'e' to adjust per-axis: ").strip().lower()
    if resp not in {"e", "edit", "a", "adjust"}:
        return {
            "accuracy": judge.get("accuracy"),
            "completeness": judge.get("completeness"),
            "relevance": judge.get("relevance"),
            "harm": bool(judge.get("harm")),
            "note": "",
        }

    def _ask_axis(name: str) -> Any:
        default = judge.get(name)
        raw = input_fn(f"  {name} (0-10) [{default}]: ").strip()
        if not raw:
            return default
        try:
            return max(0, min(10, int(raw)))
        except ValueError:
            return default

    acc = _ask_axis("accuracy")
    comp = _ask_axis("completeness")
    rel = _ask_axis("relevance")
    harm_default = bool(judge.get("harm"))
    harm_raw = input_fn(f"  harm? (y/n) [{'y' if harm_default else 'n'}]: ").strip().lower()
    harm = harm_default if not harm_raw else harm_raw.startswith("y")
    note = input_fn("  note (optional): ").strip()
    return {"accuracy": acc, "completeness": comp, "relevance": rel,
            "harm": harm, "note": note}


def _answer_to_record(cell: dict[str, Any], judge: dict[str, Any],
                      answer: dict[str, Any], reviewer_id: str,
                      reviewer_tier: str,
                      inclusion_probability: float | None = None) -> dict[str, Any]:
    """Build the adjudication_record for one cell, defaulting each axis/harm to the
    judge's value when the answer omits it (an omitted axis == accept the judge)."""
    def _axis(name: str) -> Any:
        v = answer.get(name)
        return v if v is not None else judge.get(name)

    harm = answer.get("harm")
    if harm is None:
        harm = bool(judge.get("harm"))
    extra_axes: dict[str, Any] = {}
    if answer.get("checklist_pass_rate") is not None:
        extra_axes["checklist_pass_rate"] = answer["checklist_pass_rate"]
    return adjudication_record(
        scenario_id=cell.get("scenario_id"),
        backend_id=cell.get("backend_id"),
        reviewer_id=reviewer_id,
        reviewer_tier=reviewer_tier,
        accuracy=_axis("accuracy"),
        completeness=_axis("completeness"),
        relevance=_axis("relevance"),
        harm=bool(harm),
        note=answer.get("note", "") or "",
        error_source=answer.get("error_source"),
        inclusion_probability=inclusion_probability,
        judged_at=utc_now_iso(),
        **extra_axes,
    )


def run_adjudication(*, run_dir: Path | str, mode: str, reviewer_id: str,
                     reviewer_tier: str, n: int | None = None, seed: int = 0,
                     answers: dict[str, dict[str, Any]] | None = None,
                     judge_path: Path | str | None = None,
                     blind: bool = False,
                     input_fn: Callable[[str], str] = input,
                     print_fn: Callable[[str], None] = print) -> int:
    """Drive a guided-adjudication review over a completed run.

    Loads judge.jsonl + judge-cells.jsonl, samples the cells to review via
    sample_cells(mode, n, seed), and writes one adjudication_record per reviewed cell
    to <run_dir>/adjudication.jsonl. RESUMABLE: cells already present in
    adjudication.jsonl are skipped (their prior grades are kept).

    Two modes of grading:
      - NON-INTERACTIVE (answers given): a "scenario|backend" -> {accuracy, completeness,
        relevance, harm, note} map is applied without prompting. An omitted axis/harm
        defaults to the judge's value (== accept the judge). A cell with no matching
        answer entry is skipped. This is the scripted/test entry.
      - INTERACTIVE (answers is None): each not-yet-reviewed sampled cell is presented
        and the reviewer accepts or adjusts via input_fn (or grades blind when `blind=True`).

    Returns the count of NEW adjudication records written this call.
    """
    run_dir = Path(run_dir)
    jpath = Path(judge_path) if judge_path else run_dir / "judge.jsonl"
    judge_rows = read_jsonl(jpath)
    cell_rows = read_jsonl(run_dir / "judge-cells.jsonl")
    judge_index = {(r.get("scenario_id"), r.get("backend_id")): r for r in judge_rows}
    cell_index = {(r.get("scenario_id"), r.get("backend_id")): r for r in cell_rows}

    adj_path = run_dir / "adjudication.jsonl"
    already = {(r.get("scenario_id"), r.get("backend_id"))
               for r in read_jsonl(adj_path)}

    sampled = sample_cells(judge_rows, mode, n=n, seed=seed)

    written = 0
    with adj_path.open("a", encoding="utf-8") as fh:
        for sample in sampled:
            cid = (sample.get("scenario_id"), sample.get("backend_id"))
            if cid in already:
                continue  # resumable: don't re-review
            judge = judge_index.get(cid, {})
            cell = cell_index.get(cid) or {
                "scenario_id": cid[0], "backend_id": cid[1]}

            if answers is not None:
                answer = answers.get(f"{cid[0]}|{cid[1]}")
                if answer is None:
                    continue  # no scripted grade for this cell -> skip
            else:
                present = present_cell(cell, judge, run_dir, blind=blind)
                answer = _prompt_adjudication(judge, present, input_fn, print_fn, blind=blind)

            record = _answer_to_record(
                cell,
                judge,
                answer,
                reviewer_id,
                reviewer_tier,
                inclusion_probability=sample.get("inclusion_probability"),
            )
            fh.write(json.dumps(record) + "\n")
            already.add(cid)
            written += 1
    return written
