"""Chance-corrected agreement between judge passes: Krippendorff's alpha and Gwet's AC1.

One unit is one cell; its ratings are the values the passes gave it. Alpha and AC1 are 1 for
perfect agreement, 0 for what chance would give, negative below that. ``level`` is ``"ordinal"``
for 0-10 axes (a disagreement of one point counts less than one of five) and ``"nominal"`` for
labels (any disagreement counts the same). ``gwet_ac1`` resists the prevalence paradox on
skewed binary checklist items when ``categories`` names the full nominal scale (Gwet 2008).

Stdlib only, like ``adjudicate.weighted_kappa``.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Hashable, Sequence

from .resources import NOTE_GENERATION_PROFILE, PDSQI9_CHECKLIST_KEYS

THRESHOLDS = {"acceptable": 0.667, "good": 0.8}


def krippendorff_alpha(units: Sequence[Sequence[Hashable]], level: str = "nominal",
                       order: Sequence[Hashable] | None = None) -> float | None:
    """Alpha over ``units`` (each a sequence of ratings). Returns None when fewer than two
    units carry two ratings, or when every rating is the same (no disagreement to correct)."""
    usable = [[v for v in u if v is not None] for u in units]
    usable = [u for u in usable if len(u) >= 2]
    if len(usable) < 2:
        return None
    values = sorted({v for u in usable for v in u}, key=lambda v: _rank(v, order))
    if len(values) < 2:
        return None
    # Coincidence matrix: each unit contributes its ordered pairs, weighted by 1/(m-1).
    co: Counter = Counter()
    for u in usable:
        m = len(u)
        for i, c in enumerate(u):
            for j, k in enumerate(u):
                if i != j:
                    co[(c, k)] += 1.0 / (m - 1)
    n_c = {c: sum(co[(c, k)] for k in values) for c in values}
    n = sum(n_c.values())
    if n <= 1:
        return None

    def delta2(c: Hashable, k: Hashable) -> float:
        if c == k:
            return 0.0
        if level == "nominal":
            return 1.0
        lo, hi = sorted((c, k), key=lambda v: _rank(v, order or values))
        between = [g for g in values if _rank(lo, order or values) <= _rank(g, order or values)
                   <= _rank(hi, order or values)]
        return (sum(n_c[g] for g in between) - (n_c[c] + n_c[k]) / 2) ** 2

    d_o = sum(co[(c, k)] * delta2(c, k) for c in values for k in values) / n
    d_e = sum(n_c[c] * n_c[k] * delta2(c, k) for c in values for k in values) / (n * (n - 1))
    if d_e == 0:
        return None
    return round(1.0 - d_o / d_e, 3)


def gwet_ac1(
    units: Sequence[Sequence[Hashable]],
    categories: Sequence[Hashable] | None = None,
) -> float | None:
    """Gwet's first-order agreement coefficient (AC1) for nominal/binary multi-rater units.

    Avoids Cohen's kappa and Krippendorff's alpha prevalence collapse when ratings cluster near
    100% pass or 0% defect. Supplying ``categories`` (for example ``(True, False)``) defines the
    full nominal scale so unanimous 100% agreement evaluates cleanly to ``1.0``.
    """
    usable = [[v for v in u if v is not None] for u in units]
    usable = [u for u in usable if len(u) >= 2]
    if len(usable) < 2:
        return None
    observed_vals = [v for u in usable for v in u]
    if categories is not None:
        cats = list(dict.fromkeys([*categories, *observed_vals]))
    else:
        cats = list(dict.fromkeys(observed_vals))
    q = len(cats)
    if q < 2:
        return None

    n_units = len(usable)
    pa_sum = 0.0
    pi = {c: 0.0 for c in cats}
    for u in usable:
        r_i = len(u)
        counts = Counter(u)
        pa_i = sum(cnt * (cnt - 1) for cnt in counts.values()) / (r_i * (r_i - 1))
        pa_sum += pa_i
        for c, cnt in counts.items():
            pi[c] += cnt / r_i

    p_a = pa_sum / n_units
    for c in cats:
        pi[c] /= n_units

    p_e = sum(pi[c] * (1.0 - pi[c]) for c in cats) / (q - 1)
    if p_e >= 1.0:
        return 1.0 if p_a >= 1.0 else 0.0
    return round((p_a - p_e) / (1.0 - p_e), 3)


def _rank(value: Hashable, order: Sequence[Hashable] | None) -> float:
    if order is not None and value in order:
        return float(list(order).index(value))
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float("inf")


def verdict(alpha: float | None) -> str:
    """The threshold band an alpha or AC1 falls in, named on the page beside the number."""
    if alpha is None:
        return "not measurable"
    if alpha >= THRESHOLDS["good"]:
        return "good"
    if alpha >= THRESHOLDS["acceptable"]:
        return "acceptable"
    return "below acceptable"


def _is_note_generation_rows(actor_rows: dict[str, list[dict[str, Any]]]) -> bool:
    for rows in actor_rows.values():
        for r in rows:
            if isinstance(r, dict):
                if isinstance(r.get("checklist"), dict) and "accuracy" not in r:
                    return True
                if "accuracy" in r:
                    return False
    return False


def _note_checklist_pass_count(row: dict[str, Any]) -> int:
    checklist = row.get("checklist") if isinstance(row.get("checklist"), dict) else {}
    return sum(1 for k in PDSQI9_CHECKLIST_KEYS if checklist.get(k) is True)


def _note_factual_gate(row: dict[str, Any]) -> bool | None:
    if isinstance(row.get("factual_gate_passed"), bool):
        return row["factual_gate_passed"]
    val = row.get("unsupported_specific_count")
    if isinstance(val, int) and not isinstance(val, bool):
        return val == 0
    return None


def pass_agreement(
    actor_rows: dict[str, list[dict[str, Any]]],
    *,
    profile: str | None = None,
) -> dict[str, Any]:
    """Alpha per axis across the passes in ``actor_rows`` (actor id -> judge rows), plus the
    cells whose score spread across passes is largest. For ``clinical_note_generation`` rows,
    also reports Gwet's AC1 on binary checklist items to prevent high-prevalence collapse."""
    is_note_gen = (profile == NOTE_GENERATION_PROFILE) or (
        profile is None and _is_note_generation_rows(actor_rows)
    )
    cells: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for actor, rows in actor_rows.items():
        for r in rows:
            cells.setdefault((r["scenario_id"], r["backend_id"]), {})[actor] = r

    if is_note_gen:
        alpha: dict[str, Any] = {}
        factual_units = [
            [_note_factual_gate(r) for r in by_actor.values()]
            for by_actor in cells.values()
        ]
        f_alpha = krippendorff_alpha(factual_units, "nominal")
        f_ac1 = gwet_ac1(factual_units, categories=(True, False))
        alpha["factual_gate_passed"] = {
            "alpha": f_alpha,
            "ac1": f_ac1,
            "level": "nominal",
            "verdict": verdict(f_ac1 if f_ac1 is not None else f_alpha),
        }
        for key in PDSQI9_CHECKLIST_KEYS:
            units = [
                [
                    (r.get("checklist") or {}).get(key)
                    if isinstance(r.get("checklist"), dict)
                    else None
                    for r in by_actor.values()
                ]
                for by_actor in cells.values()
            ]
            k_val = krippendorff_alpha(units, "nominal")
            ac1_val = gwet_ac1(units, categories=(True, False))
            alpha[key] = {
                "alpha": k_val,
                "ac1": ac1_val,
                "level": "nominal",
                "verdict": verdict(ac1_val if ac1_val is not None else k_val),
            }
        count_units = [
            [_note_checklist_pass_count(r) for r in by_actor.values()]
            for by_actor in cells.values()
        ]
        c_alpha = krippendorff_alpha(count_units, "ordinal")
        alpha["checklist_pass_count"] = {
            "alpha": c_alpha,
            "level": "ordinal",
            "verdict": verdict(c_alpha),
        }
        spread = []
        for (scenario, backend), by_actor in cells.items():
            counts = {a: _note_checklist_pass_count(r) for a, r in by_actor.items()}
            defects = {
                a: int(r.get("unsupported_specific_count") or 0)
                for a, r in by_actor.items()
            }
            if len(counts) >= 2:
                c_range = max(counts.values()) - min(counts.values())
                d_range = max(defects.values()) - min(defects.values())
                spread.append(
                    {
                        "scenario_id": scenario,
                        "backend_id": backend,
                        "checklist_pass_counts": counts,
                        "unsupported_specific_counts": defects,
                        "range": c_range,
                        "defect_range": d_range,
                    }
                )
        spread.sort(
            key=lambda s: (-s["range"], -s["defect_range"], s["scenario_id"], s["backend_id"])
        )
        return {
            "schema_version": "judge_consensus.v1",
            "rubric_profile": NOTE_GENERATION_PROFILE,
            "actors": sorted(actor_rows),
            "n_cells": len(cells),
            "alpha": alpha,
            "thresholds": dict(THRESHOLDS),
            "spread_cells": spread[:10],
        }

    from .reconcile import cell_benchmark_score

    axes = {
        "accuracy": "ordinal", "completeness": "ordinal", "relevance": "ordinal",
        "harm": "nominal", "abstention_outcome": "nominal", "citation_groundedness": "nominal",
    }
    alpha = {}
    for axis, level in axes.items():
        units = [[r.get(axis) for r in by_actor.values()] for by_actor in cells.values()]
        value = krippendorff_alpha(units, level)
        alpha[axis] = {"alpha": value, "level": level, "verdict": verdict(value)}
    spread = []
    for (scenario, backend), by_actor in cells.items():
        scores = {a: cell_benchmark_score(r) for a, r in by_actor.items()}
        nums = [s for s in scores.values() if s is not None]
        if len(nums) >= 2:
            spread.append({"scenario_id": scenario, "backend_id": backend,
                           "scores": scores, "range": round(max(nums) - min(nums), 1)})
    spread.sort(key=lambda s: (-s["range"], s["scenario_id"], s["backend_id"]))
    return {"schema_version": "judge_consensus.v1", "actors": sorted(actor_rows),
            "n_cells": len(cells), "alpha": alpha, "thresholds": dict(THRESHOLDS),
            "spread_cells": spread[:10]}
