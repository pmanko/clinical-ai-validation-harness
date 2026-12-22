"""End-to-end multi-tier evaluator for ``clinical_note_generation`` run packets.

Executes and compiles separated epistemic evaluation tables over a canonical ``<run_dir>/``:
  1. **Tier 1 (Deterministic & Corpus Health + Check Precision)**: Reads ``tier1-metrics.json``
     and scores deterministic drift/hygiene check precision and fault recall against Tier 2
     consensus verdicts.
  2. **Tier 2a (Bidirectional Fact & Gap Audit)**: Aggregates forward three-way atomic claim
     verdicts from ``judge.jsonl`` alongside physically blinded reverse extraction recall and
     gap-leakage counts from ``pairwise.run_reverse_extraction``.
  3. **Tier 2b (Adapted eight-item checklist & position-swapped pairwise)**: Runs a
     blinded cross-family judge panel via ``judge_runner``, reports Krippendorff's alpha and
     Gwet's AC1 per criterion, and runs position-swapped pairwise comparisons for Bradley-Terry
     ranking.
  4. **Tier 3 (Human review)**: Queue priority cases and a seeded random sample.
     Report a human checklist mean only for complete, unambiguous coverage of an arm.
"""

from __future__ import annotations

import argparse
from argparse import Namespace
import json
from pathlib import Path
import time
from typing import Any

from .adjudicate import _is_priority, ppi_mean, read_jsonl, sample_cells, weighted_ppi_mean
from .blinding import write_bundles
from .judge_aggregate import note_arm_summary
from .judge_runner import _effective_run_id, judge_passes, parse_judges
from .judging import judge_summary, load_judge_cards
from .pairwise import run_pairwise_panel, run_reverse_extraction
from .resources import NOTE_GENERATION_PROFILE, PDSQI9_CHECKLIST_KEYS


def score_tier1_check_precision(
    cells: list[dict[str, Any]],
    judge_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare Tier 1 deterministic cell flags against Tier 2 consensus factual/checklist faults."""
    j_by_cell = {(str(r["scenario_id"]), str(r["backend_id"])): r for r in judge_rows}
    tp_drift = fp_drift = fn_drift = tn_drift = 0
    tp_any = fp_any = fn_any = tn_any = 0
    compared = 0

    for cell in cells:
        key = (str(cell["scenario_id"]), str(cell["backend_id"]))
        jrow = j_by_cell.get(key)
        if jrow is None:
            continue
        t1 = cell.get("tier1_flags")
        if not isinstance(t1, dict):
            continue
        compared += 1
        t1_drift_fault = bool(t1.get("drift_failed"))
        t1_any_fault = bool(t1.get("drift_failed") or t1.get("hygiene_failed"))

        j_factual_fault = not bool(
            jrow.get("factual_gate_passed", int(jrow.get("unsupported_specific_count") or 0) == 0)
        )
        cl = jrow.get("checklist") if isinstance(jrow.get("checklist"), dict) else {}
        j_any_fault = j_factual_fault or any(cl.get(k) is False for k in PDSQI9_CHECKLIST_KEYS)

        if t1_drift_fault and j_factual_fault:
            tp_drift += 1
        elif t1_drift_fault and not j_factual_fault:
            fp_drift += 1
        elif not t1_drift_fault and j_factual_fault:
            fn_drift += 1
        else:
            tn_drift += 1

        if t1_any_fault and j_any_fault:
            tp_any += 1
        elif t1_any_fault and not j_any_fault:
            fp_any += 1
        elif not t1_any_fault and j_any_fault:
            fn_any += 1
        else:
            tn_any += 1

    def _rates(tp: int, fp: int, fn: int, tn: int) -> dict[str, Any]:
        marked = tp + fp
        faults = tp + fn
        return {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "marked": marked,
            "judged_faults": faults,
            "precision": round(tp / marked, 4) if marked else None,
            "fault_recall": round(tp / faults, 4) if faults else None,
        }

    return {
        "schema_version": "note_tier1_check_precision.v1",
        "compared_cells": compared,
        "drift_vs_factual_defect": _rates(tp_drift, fp_drift, fn_drift, tn_drift),
        "tier1_any_vs_judged_defect": _rates(tp_any, fp_any, fn_any, tn_any),
    }


def _checklist_review(
    arm: str,
    cells: list[dict[str, Any]],
    judges: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
) -> dict[str, Any]:
    """Priority cases and random additions have different chances of being reviewed."""
    expected = {c["scenario_id"] for c in cells if c["backend_id"] == arm}

    def machine_scores() -> dict[str, float]:
        values: dict[str, float] = {}
        seen: set[str] = set()
        for row in judges:
            sid = row.get("scenario_id")
            if row.get("backend_id") != arm or sid not in expected:
                continue
            if sid in seen:
                values.pop(sid, None)
                continue
            seen.add(sid)
            rate = row.get("checklist_pass_rate")
            if type(rate) in (int, float) and 0 <= rate <= 1:
                values[sid] = float(rate)
        return values

    human: dict[str, float] = {}
    probs: dict[str, float] = {}
    seen_h: set[str] = set()
    invalid_or_duplicate = False
    for row in reviews:
        sid = row.get("scenario_id")
        if row.get("backend_id") != arm or sid not in expected:
            continue
        if sid in seen_h:
            invalid_or_duplicate = True
            human.pop(sid, None)
            probs.pop(sid, None)
            continue
        seen_h.add(sid)
        axes = row.get("axes") or {}
        rate = axes.get("checklist_pass_rate") if isinstance(axes, dict) else None
        if type(rate) in (int, float) and 0 <= rate <= 1:
            human[sid] = float(rate)
            p = row.get("inclusion_probability")
            if isinstance(p, (int, float)) and not isinstance(p, bool) and 0.0 < float(p) <= 1.0:
                probs[sid] = float(p)
        else:
            invalid_or_duplicate = True

    machine = machine_scores()
    if not invalid_or_duplicate and machine.keys() == human.keys() == expected:
        return ppi_mean(machine, human, clamp_bounds=(0.0, 1.0))

    if (
        not invalid_or_duplicate
        and machine.keys() == expected
        and 0 < len(human) < len(expected)
        and probs.keys() == human.keys()
    ):
        pri_sids = {
            r["scenario_id"]
            for r in judges
            if r.get("backend_id") == arm and r.get("scenario_id") in expected and _is_priority(r)
        }
        nonpri_sids = expected - pri_sids
        if (
            pri_sids.issubset(human.keys())
            and all(abs(probs[s] - 1.0) <= 1e-6 for s in pri_sids)
            and (not nonpri_sids or bool(nonpri_sids & human.keys()))
        ):
            return weighted_ppi_mean(machine, human, probs, clamp_bounds=(0.0, 1.0))

    return {
        "point": None,
        "ci_low": None,
        "ci_high": None,
        "rectifier": None,
        "n_all": len(expected),
        "n_labeled": len(machine.keys() & human.keys()),
        "judge_only_mean": (
            ppi_mean(machine, {})["judge_only_mean"] if machine.keys() == expected else None
        ),
        "note": "Human estimate withheld. Each case needs one valid judge score and one resolved human score.",
    }


def compile_note_eval_report(run_dir: Path | str) -> dict[str, Any]:
    """Compile separated Tier 1, Tier 2a, Tier 2b, and Tier 3 tables and write Markdown + JSON."""
    rd = Path(run_dir).resolve()
    cells = [
        json.loads(ln)
        for ln in (rd / "judge-cells.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    arms = sorted({str(c["backend_id"]) for c in cells})
    tier1 = (
        json.loads((rd / "tier1-metrics.json").read_text(encoding="utf-8"))
        if (rd / "tier1-metrics.json").is_file()
        else {}
    )
    judge_rows = (
        [
            json.loads(ln)
            for ln in (rd / "judge.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        if (rd / "judge.jsonl").is_file()
        else []
    )
    j_sum = judge_summary(rd)
    cards = load_judge_cards(rd)
    note_summaries = {s["backend"]: s for s in note_arm_summary(judge_rows, arms)} if judge_rows else {}
    consensus = (
        json.loads((rd / "judges" / "consensus.json").read_text(encoding="utf-8"))
        if (rd / "judges" / "consensus.json").is_file()
        else {}
    )
    rev_ext = (
        json.loads((rd / "judges" / "reverse-extraction.json").read_text(encoding="utf-8"))
        if (rd / "judges" / "reverse-extraction.json").is_file()
        else {}
    )
    pairwise = (
        json.loads((rd / "judges" / "pairwise.json").read_text(encoding="utf-8"))
        if (rd / "judges" / "pairwise.json").is_file()
        else {}
    )
    check_prec = score_tier1_check_precision(cells, judge_rows) if judge_rows else {}
    if check_prec:
        (rd / "judges").mkdir(parents=True, exist_ok=True)
        (rd / "judges" / "tier1-check-precision.json").write_text(
            json.dumps(check_prec, indent=2) + "\n", encoding="utf-8"
        )

    queue = sample_cells(judge_rows, mode="triage", seed=42) if judge_rows else []
    adj_rows = read_jsonl(rd / "adjudication.jsonl") if (rd / "adjudication.jsonl").is_file() else []
    ppi_by_arm = {
        arm: _checklist_review(arm, cells, judge_rows, adj_rows) for arm in arms
    }

    # Lexicographic ranking:
    # 1. Tier 1 FHIR + drift pass rate == 1.0
    # 2. Tier 2a factual_gate_pass_rate (desc) & reverse-extraction gap_leakage_count == 0 & note_only_recall (desc)
    # 3. Tier 2b checklist_pass_rate (desc) & pairwise Bradley-Terry strength (desc)
    # 4. Tier 1 anti-homogenization (lower intra-patient 3-gram overlap & cue shortcut rate)
    bt_by_arm = {
        row["arm"]: float(row["bradley_terry_strength"])
        for row in (pairwise.get("leaderboard") or [])
    }
    t1_arms = (tier1.get("arms") or {}) if isinstance(tier1, dict) else {}
    rev_arms = (rev_ext.get("per_arm") or {}) if isinstance(rev_ext, dict) else {}

    def _lex_key(arm: str) -> tuple[Any, ...]:
        t1_m = t1_arms.get(arm) or {}
        ns = note_summaries.get(arm) or {}
        rv = rev_arms.get(arm) or {}
        gate_a = (
            1
            if (
                int(t1_m.get("fhir_errors", 0)) == 0
                and float(t1_m.get("drift_pass_rate", 0.0)) >= 0.98
                and float(t1_m.get("hygiene_pass_rate", 0.0)) >= 0.98
            )
            else 0
        )
        factual_rate = float(ns.get("factual_gate_pass_rate") or 0.0)
        unsup_cnt = int(ns.get("unsupported_specific_total") or 0)
        gap_leaks = int(rv.get("gap_leakage_count") or 0)
        no_rec = float(rv.get("note_only_recall") or 0.0)
        cl_rate = float(ns.get("checklist_pass_rate") or 0.0)
        bt_val = float(bt_by_arm.get(arm, 1.0))
        overlap = float(t1_m.get("mean_intra_patient_3gram_overlap", 1.0))
        return (
            -gate_a,
            gap_leaks,
            -factual_rate,
            unsup_cnt,
            -no_rec,
            -cl_rate,
            -bt_val,
            overlap,
            arm,
        )

    ordered_arms = sorted(arms, key=_lex_key)

    payload = {
        "schema_version": "clinical_note_eval_report.v1",
        "run_id": rd.name,
        "rubric_profile": NOTE_GENERATION_PROFILE,
        "ordered_arms": ordered_arms,
        "judge_summary": j_sum,
        "judge_cards": cards,
        "tier1": tier1,
        "tier1_check_precision": check_prec,
        "tier2a_atomic_and_reverse": {
            "forward_atomic": note_summaries,
            "reverse_extraction": rev_ext,
        },
        "tier2b_checklist_and_pairwise": {
            "checklist_summary": note_summaries,
            "consensus": consensus,
            "pairwise": pairwise,
        },
        "tier3_adjudication": {
            "triage_queue_count": len(queue),
            "triage_queue": queue,
            "adjudicated_count": len(adj_rows),
            "ppi_checklist_pass_rate": ppi_by_arm,
        },
    }
    (rd / "note-eval-report.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    (rd / "note-eval-report.md").write_text(_render_markdown(payload), encoding="utf-8")
    return payload


def _render_markdown(report: dict[str, Any]) -> str:
    arms: list[str] = report["ordered_arms"]
    t1_arms = (report.get("tier1") or {}).get("arms") or {}
    ns_map = (report.get("tier2a_atomic_and_reverse") or {}).get("forward_atomic") or {}
    rev_map = ((report.get("tier2a_atomic_and_reverse") or {}).get("reverse_extraction") or {}).get(
        "per_arm"
    ) or {}
    pw = (report.get("tier2b_checklist_and_pairwise") or {}).get("pairwise") or {}
    pw_map = {r["arm"]: r for r in (pw.get("leaderboard") or [])}
    cons = (report.get("tier2b_checklist_and_pairwise") or {}).get("consensus") or {}
    cards = report.get("judge_cards") or []
    cp = report.get("tier1_check_precision") or {}
    t3 = report.get("tier3_adjudication") or {}

    lines = [
        f"# Synthetic Clinical Note Evaluation — `{report['run_id']}`",
        "",
        f"**Judge Provenance:** {report['judge_summary'].get('sentence', 'Not judged.')}",
        "",
    ]
    self_pref_warnings = [
        f"`{c['actor_id']}` ({c.get('judge_family')}) overlaps {', '.join(c.get('self_preference_arms') or [])}"
        for c in cards
        if c.get("self_preference_risk")
    ]
    if self_pref_warnings:
        lines.append(
            "**Self-Preference Audit Flags:** " + "; ".join(self_pref_warnings)
        )
        lines.append("")

    # Table 1: Tier 1
    lines.extend(
        [
            "## 1. Tier 1 — Deterministic Standards, Drift, and Corpus Health (Zero LLM)",
            "",
            "| Arm | Notes | FHIR Errors | Drift Pass | Hygiene Pass | Verbatim `note_only` | Cue Shortcut Rate | Intra-Pt 3-gram Overlap | Opening Entropy | Mean Latency | Projected 5,284-Pt Cost |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for arm in arms:
        m = t1_arms.get(arm) or {}
        if not m:
            continue
        lines.append(
            f"| `{arm}` | {m.get('total_notes', 0)} | {m.get('fhir_errors', 0)} | "
            f"{float(m.get('drift_pass_rate', 0.0)):.1%} | {float(m.get('hygiene_pass_rate', 0.0)):.1%} | "
            f"{m.get('note_only_verbatim_count', 0)} | {float(m.get('note_only_cue_shortcut_rate', 0.0)):.1%} | "
            f"{float(m.get('mean_intra_patient_3gram_overlap', 0.0)):.3f} | "
            f"{float(m.get('opening_bigram_entropy_bits', 0.0)):.2f} bits | "
            f"{float(m.get('mean_latency_ms', 0.0)):.0f} ms | "
            f"${float(m.get('projected_full_release_cost_usd', 0.0)):.2f} |"
        )
    if cp.get("compared_cells"):
        d_cp = cp.get("drift_vs_factual_defect") or {}
        lines.extend(
            [
                "",
                f"*Tier 1 Guardrail Meta-Audit ({cp['compared_cells']} chart cells vs. Tier 2 consensus):* "
                f"drift markings={d_cp.get('marked', 0)}, judged factual defects={d_cp.get('judged_faults', 0)}, "
                f"precision={d_cp.get('precision')}, fault_recall={d_cp.get('fault_recall')}.",
            ]
        )

    # Table 2: Tier 2a
    if ns_map or rev_map:
        lines.extend(
            [
                "",
                "## 2. Tier 2a — Bidirectional Factuality & Intentional-Gap Audit",
                "",
                "| Arm | Charts | Factual Gate Pass | Supported Claims | Benign Framing | Unsupported Specifics | Blind `note_only` Recall | Blind Anchor Recall | Blind Gap Leaks |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for arm in arms:
            ns = ns_map.get(arm) or {}
            rv = rev_map.get(arm) or {}
            fg = (
                f"{float(ns['factual_gate_pass_rate']):.1%}"
                if ns.get("factual_gate_pass_rate") is not None
                else "—"
            )
            no_rec = (
                f"{float(rv['note_only_recall']):.1%} ({rv['note_only_recovered']}/{rv['note_only_total']})"
                if rv
                else "—"
            )
            anc_rec = (
                f"{float(rv['anchor_recall']):.1%} ({rv['anchor_recovered']}/{rv['anchor_total']})"
                if rv
                else "—"
            )
            leaks = str(rv.get("gap_leakage_count")) if rv else "—"
            lines.append(
                f"| `{arm}` | {ns.get('n', rv.get('n_charts', 0))} | {fg} | "
                f"{ns.get('supported_claim_total', '—')} | {ns.get('benign_framing_total', '—')} | "
                f"{ns.get('unsupported_specific_total', '—')} | {no_rec} | {anc_rec} | {leaks} |"
            )

    per_judge = (cons.get("judges") or {}).get("per_judge") or {}
    if per_judge:
        lines.extend([
            "",
            "### Claim counts by judge",
            "",
            "Judges split notes into claims independently. The panel totals above combine "
            "per-chart counts and do not measure agreement on individual claims.",
            "",
            "| Judge | Arm | Charts | Total claims | Unsupported |",
            "| --- | --- | ---: | ---: | ---: |",
        ])
        for judge, group in per_judge.items():
            for row in group.get("note_summary") or []:
                unsupported = row["unsupported_specific_total"]
                total = row["supported_claim_total"] + row["benign_framing_total"] + unsupported
                lines.append(
                    f"| `{judge}` | `{row['backend']}` | {row['n']} | {total} | {unsupported} |"
                )

    # Table 3: Tier 2b
    if ns_map:
        lines.extend(
            [
                "",
                "## 3. Tier 2b — Adapted eight-item checklist and paired comparisons",
                "",
                "| Lexicographic Rank | Arm | Checklist Mean (/8) | Criteria Pass Rate | Consistent Wins | Ties | Consistent Losses | Position Flips | Bradley-Terry Strength |",
                "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for rank, arm in enumerate(arms, 1):
            ns = ns_map.get(arm) or {}
            p = pw_map.get(arm) or {}
            c_mean = ns.get("mean_checklist_pass_count")
            c_rate = ns.get("checklist_pass_rate")
            lines.append(
                f"| {rank} | `{arm}` | {c_mean if c_mean is not None else '—'} | "
                f"{f'{float(c_rate):.1%}' if c_rate is not None else '—'} | "
                f"{p.get('consistent_wins', '—')} | {p.get('ties', '—')} | "
                f"{p.get('consistent_losses', '—')} | {p.get('position_flips', '—')} | "
                f"{p.get('bradley_terry_strength', '—')} |"
            )

        alpha_block = cons.get("alpha") or {}
        if alpha_block:
            lines.extend(
                [
                    "",
                    "### Cross-Family Inter-Judge Reliability (Krippendorff's Alpha & Gwet's AC1)",
                    "",
                    "| Axis / Criterion | Krippendorff's Alpha | Gwet's AC1 | Reliability Band |",
                    "| --- | ---: | ---: | --- |",
                ]
            )
            for axis_key, info in alpha_block.items():
                a_str = "—" if info.get("alpha") is None else f"{info['alpha']:.3f}"
                g_str = "—" if info.get("ac1") is None else f"{info['ac1']:.3f}"
                lines.append(f"| `{axis_key}` | {a_str} | {g_str} | {info.get('verdict', '—')} |")

    # Table 4: Tier 3
    lines.extend(
        [
            "",
            "## 4. Tier 3 — Human review coverage",
            "",
            f"- **Triage + 15% Seeded Random Calibration Queue:** {t3.get('triage_queue_count', 0)} chart cells queued.",
            f"- **Review records (`adjudication.jsonl`)** — {t3.get('adjudicated_count', 0)}.",
        ]
    )
    for arm, estimate in t3.get("ppi_checklist_pass_rate", {}).items():
        coverage = f"{estimate['n_labeled']}/{estimate['n_all']} matched checklist scores"
        result = (
            estimate["note"] if estimate["point"] is None
            else f"Human checklist mean {estimate['point']:.1%}."
        )
        lines.append(f"- `{arm}` has {coverage}. {result}")
    if t3.get("triage_queue"):
        lines.append("- **Priority Review Cells:** " + ", ".join(
            f"`{c['scenario_id']}/{c['backend_id']}` ({c['why_selected']})"
            for c in t3["triage_queue"][:10]
        ))
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run multi-tier evaluation on a note-generation run packet.")
    parser.add_argument("run_dir", type=Path, help="Path to exported note evaluation run directory.")
    parser.add_argument(
        "--judge",
        dest="judges",
        action="append",
        help="Judge spec agent:model:effort[:passes] (repeatable).",
    )
    parser.add_argument("--judge-passes", type=int, default=1)
    parser.add_argument("--pairwise", action="store_true", help="Run position-swapped pairwise ranking.")
    parser.add_argument(
        "--anchor-arm",
        dest="anchor_arms",
        action="append",
        default=None,
        help="Optional anchor arm(s) for linear-cost pairwise tournament.",
    )
    parser.add_argument(
        "--reverse-extract",
        action="store_true",
        help="Run physically blinded reverse clinical extraction.",
    )
    parser.add_argument(
        "--extractor",
        default=None,
        help="Optional agent:model:effort spec for blind reverse extraction (defaults to first --judge).",
    )
    parser.add_argument(
        "--reuse-judges",
        action="store_true",
        help="Skip pointwise judge_passes if judge.jsonl already exists and run remaining stages.",
    )
    parser.add_argument(
        "--compile-only",
        action="store_true",
        help="Recompile separated Markdown/JSON report from existing artifacts without calling judges.",
    )
    args = parser.parse_args(argv)
    rd = args.run_dir.resolve()
    if not rd.is_dir():
        raise SystemExit(f"Run directory not found: {rd}")

    if not args.compile_only:
        cells = [
            json.loads(ln)
            for ln in (rd / "judge-cells.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        if not any((rd / "judge-bundles").glob("*.jsonl")):
            write_bundles(rd, cells, _effective_run_id(rd))
        stamp = time.strftime("%Y%m%d-%H%M%S")
        work_dir = rd / "judge-work" / f"note-eval-{stamp}"
        work_dir.mkdir(parents=True, exist_ok=True)
        run_args = Namespace(
            judges=args.judges,
            judge_passes=args.judge_passes,
            agent="claude",
            blind=True,
            add=False,
            work_dir=str(work_dir),
            _judge_stamp=stamp,
        )
        judges = parse_judges(run_args)
        if not (args.reuse_judges and (rd / "judge.jsonl").is_file()):
            judge_passes(run_args, rd, work_dir)
        if args.reverse_extract:
            ext_spec = (
                parse_judges(Namespace(judges=[args.extractor], judge_passes=1, agent="claude"))[0]
                if args.extractor
                else judges[0]
            )
            run_reverse_extraction(run_args, rd, ext_spec, work_dir=work_dir / "reverse-extract")
        if args.pairwise:
            run_pairwise_panel(
                run_args,
                rd,
                judges,
                anchor_arms=args.anchor_arms,
                work_dir=work_dir / "pairwise",
            )

    report = compile_note_eval_report(rd)
    print((rd / "note-eval-report.md").read_text(encoding="utf-8"))
    return 0 if report["ordered_arms"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
