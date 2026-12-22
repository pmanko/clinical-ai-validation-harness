"""Tests for synthetic clinical note evaluation extensions in `clinical_eval_core`."""

from __future__ import annotations

from argparse import Namespace
import json
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from clinical_eval_core.adjudicate import (
    adjudication_record,
    ppi_mean,
    run_adjudication,
    sample_cells,
    weighted_ppi_mean,
)
from clinical_eval_core.agreement import gwet_ac1, pass_agreement
from clinical_eval_core.blinding import write_bundles
import clinical_eval_core.judge_runner as jr
from clinical_eval_core.judge_runner import (
    _minimal_judge_env,
    _validate_session_rows,
    run_judge_command,
    run_judge_role,
)
from clinical_eval_core.judging import judge_card_line, self_preference
from clinical_eval_core.note_eval import compile_note_eval_report, score_tier1_check_precision
from clinical_eval_core.pairwise import (
    bradley_terry_scores,
    build_swapped_pairs,
    pairwise_summary,
    resolve_swapped_verdicts,
    score_reverse_extraction,
    stage_blind_extraction_dir,
)
from clinical_eval_core.resources import (
    NOTE_GENERATION_PROFILE,
    PDSQI9_CHECKLIST_KEYS,
    read_judge_brief_text,
    read_rubric_text,
    run_rubric_profile,
)


def _all_true_checklist(**overrides: bool) -> dict[str, bool]:
    base = {k: True for k in PDSQI9_CHECKLIST_KEYS}
    base.update(overrides)
    return base


def test_gwet_ac1_handles_high_prevalence_and_unanimous_binary_agreement() -> None:
    # Unanimous True across 5 units with explicit binary scale -> 1.0 (where alpha is None)
    unanimous = [[True, True, True] for _ in range(5)]
    assert gwet_ac1(unanimous, categories=(True, False)) == 1.0

    # High-prevalence case (9/10 agree True, 1/10 split): AC1 stays high (~0.89), resisting kappa collapse
    skewed = [[True, True] for _ in range(9)] + [[True, False]]
    ac1 = gwet_ac1(skewed, categories=(True, False))
    assert ac1 == 0.89

    # Random 50/50 split -> 0.0
    chance = [[True, True], [False, False], [True, False], [False, True]]
    assert gwet_ac1(chance, categories=(True, False)) == 0.0


def test_agy_judge_role_enforces_plan_sandbox_and_family_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setenv("GITHUB_TOKEN", "secret-gh")
    monkeypatch.setenv("AGY_ACCOUNT", "work-acct")

    def fake_run(cmd, *, cwd=None, stdin=None, stdout=None, stderr=None, env=None, capture_output=False, text=False):
        cmd_list = [str(c) for c in cmd]
        if "--version" in cmd_list:
            return subprocess.CompletedProcess(cmd_list, 0, stdout="1.6.0\n", stderr="")
        recorded.append((cmd_list, dict(env or {})))
        if stdout is not None:
            stdout.write("```json\n[]\n```\n")
            stdout.flush()
        return subprocess.CompletedProcess(cmd_list, 0)

    monkeypatch.setattr(jr.subprocess, "run", fake_run)
    workdir = tmp_path / "work"
    workdir.mkdir()
    out_agy = tmp_path / "agy.md"
    ans = run_judge_role(
        Namespace(),
        workdir,
        "Score notes",
        out_agy,
        agent="agy",
        env={"REVIEW_MODEL": "gemini-4-hydrogen-high", "REVIEW_REASONING": "high"},
    )
    assert "```json" in ans
    cmd, env = recorded[-1]
    assert cmd[0] == "agy"
    assert "--sandbox" in cmd
    assert "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "plan"
    assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "gemini-4-hydrogen-high"
    assert "--effort" in cmd and cmd[cmd.index("--effort") + 1] == "high"
    assert "GITHUB_TOKEN" not in env
    assert env.get("AGY_ACCOUNT") == "work-acct"

    card = json.loads(Path(f"{out_agy}.card.json").read_text(encoding="utf-8"))
    assert judge_card_line(card) == "gemini-4-hydrogen-high, reasoning high, Antigravity CLI 1.6.0"

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "run_meta.json").write_text(
        json.dumps(
            {
                "run_id": "r1",
                "backends": {
                    "gemma_local": {"modelName": "gemma-4-26b-a4b-it"},
                    "sonnet_cli": {"modelName": "claude-sonnet-5-5"},
                },
            }
        ),
        encoding="utf-8",
    )
    sp = self_preference(card, run_dir)
    assert sp["judge_family"] == "google"
    assert sp["self_preference_risk"] is True
    assert sp["self_preference_arms"] == ["gemma_local"]

    # Vendor-prefixed OpenRouter judge model ID resolves family cleanly too
    or_sp = self_preference({"model": "anthropic/claude-sonnet-5.5"}, run_dir)
    assert or_sp["judge_family"] == "anthropic"
    assert or_sp["self_preference_risk"] is True
    assert or_sp["self_preference_arms"] == ["sonnet_cli"]


def test_note_generation_profile_end_to_end_blind_multi_judge_and_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "PDSQI-9" in read_rubric_text(NOTE_GENERATION_PROFILE)
    assert "supported_claim_count" in read_judge_brief_text(NOTE_GENERATION_PROFILE)

    run_dir = tmp_path / "eval-packet"
    (run_dir / "charts").mkdir(parents=True)
    (run_dir / "charts" / "pt-1.snapshot.txt").write_text("Structured HIV timeline", encoding="utf-8")
    (run_dir / "run_meta.json").write_text(
        json.dumps(
            {
                "run_id": "note-run",
                "rubric_profile": NOTE_GENERATION_PROFILE,
                "backends": {
                    "gemma_26b": {"modelName": "gemma-4-26b-a4b-it"},
                    "sonnet": {"modelName": "claude-sonnet-5-5"},
                },
            }
        ),
        encoding="utf-8",
    )
    assert run_rubric_profile(run_dir) == NOTE_GENERATION_PROFILE

    cells = [
        {
            "scenario_id": "pt-1",
            "backend_id": "gemma_26b",
            "snapshot_file": "charts/pt-1.snapshot.txt",
            "answer_section": "Visit 1: TDF/3TC/DTG active. Missed 2 doses.",
            "tier1_flags": {"drift_failed": True, "hygiene_failed": False},
        },
        {
            "scenario_id": "pt-1",
            "backend_id": "sonnet",
            "snapshot_file": "charts/pt-1.snapshot.txt",
            "answer_section": "Visit 1: TDF/3TC/DTG continued, viral load pending.",
            "tier1_flags": {"drift_failed": False, "hygiene_failed": False},
        },
    ]
    (run_dir / "judge-cells.jsonl").write_text(
        "\n".join(json.dumps(c) for c in cells) + "\n", encoding="utf-8"
    )
    (run_dir / "tier1-metrics.json").write_text(
        json.dumps(
            {
                "arms": {
                    "gemma_26b": {
                        "total_notes": 4,
                        "fhir_errors": 0,
                        "drift_pass_rate": 1.0,
                        "hygiene_pass_rate": 1.0,
                        "note_only_verbatim_count": 0,
                        "note_only_cue_shortcut_rate": 0.0,
                        "mean_intra_patient_3gram_overlap": 0.08,
                        "opening_bigram_entropy_bits": 2.0,
                        "mean_latency_ms": 2100,
                        "projected_full_release_cost_usd": 0.0,
                    },
                    "sonnet": {
                        "total_notes": 4,
                        "fhir_errors": 0,
                        "drift_pass_rate": 1.0,
                        "hygiene_pass_rate": 1.0,
                        "note_only_verbatim_count": 0,
                        "note_only_cue_shortcut_rate": 0.0,
                        "mean_intra_patient_3gram_overlap": 0.05,
                        "opening_bigram_entropy_bits": 2.0,
                        "mean_latency_ms": 5400,
                        "projected_full_release_cost_usd": 18.0,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    write_bundles(run_dir, cells, "note-run")
    blind_map = json.loads((run_dir / "judge-blind-map.json").read_text(encoding="utf-8"))["scenarios"]["pt-1"]
    letter_for = {arm: letter for letter, arm in blind_map.items()}

    def fake_judge_role(args, workdir, prompt, out, *, agent, env=None):
        rows = [
            {
                "scenario_id": "pt-1",
                "backend_id": letter_for["sonnet"],
                "supported_claim_count": 12 if agent == "codex" else 20,
                "benign_framing_count": 2,
                "unsupported_specific_count": 0,
                "unsupported_claims": [],
                "checklist": _all_true_checklist(),
                "failed_criteria_evidence": [],
                "note": "Clean longitudinal sequence.",
            },
            {
                "scenario_id": "pt-1",
                "backend_id": letter_for["gemma_26b"],
                "supported_claim_count": 10,
                "benign_framing_count": 2,
                "unsupported_specific_count": 1,
                "unsupported_claims": [
                    {
                        "visit_date": "2006-05-10",
                        "claim": "Viral load 400 copies/mL",
                        "defect_type": "gap_violation",
                        "evidence": "VL pending on 2006-05-10",
                    }
                ],
                "checklist": _all_true_checklist(gap_handling_natural=False),
                "failed_criteria_evidence": [
                    {
                        "criterion": "gap_handling_natural",
                        "visit_date": "2006-05-10",
                        "quote": "Viral load 400 copies/mL",
                        "reason": "Pending lab given a numeric value.",
                    }
                ],
                "note": "Leaked pending viral load value.",
            },
        ]
        text = "```json\n" + json.dumps(rows, indent=2) + "\n```\n"
        out.write_text(text, encoding="utf-8")
        Path(f"{out}.card.json").write_text(
            json.dumps(
                {
                    "agent": agent,
                    "agent_version": "1.0",
                    "model": (env or {}).get("REVIEW_MODEL", "m"),
                    "reasoning_effort": (env or {}).get("REVIEW_REASONING", "high"),
                    "sampling": "provider default",
                    "role": "judge",
                    "started_at": "2026-12-18T00:00:00Z",
                    "finished_at": "2026-12-18T00:00:05Z",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return text

    monkeypatch.setattr(jr, "run_judge_role", fake_judge_role)
    rc = run_judge_command(
        Namespace(
            run_dir=str(run_dir),
            judges=["codex:gpt-6.1-sol:high", "agy:gemini-4-hydrogen-high:high"],
            judge_passes=1,
            agent="codex",
            blind=True,
            add=False,
            work_dir=None,
        )
    )
    assert rc == 0

    compiled = compile_note_eval_report(run_dir)
    assert compiled["ordered_arms"] == ["sonnet", "gemma_26b"]
    cp = compiled["tier1_check_precision"]["drift_vs_factual_defect"]
    assert cp["precision"] == 1.0
    assert cp["fault_recall"] == 1.0
    triage = compiled["tier3_adjudication"]["triage_queue"]
    assert triage[0]["backend_id"] == "gemma_26b"
    assert "unsupported-claim" in triage[0]["why_selected"]
    markdown = (run_dir / "note-eval-report.md").read_text()
    assert "| `codex-gpt-6.1-sol-high` | `sonnet` | 1 | 14 | 0 |" in markdown
    assert "| `agy-gemini-4-hydrogen-high-high` | `sonnet` | 1 | 22 | 0 |" in markdown
    assert "independently" in markdown
    assert "eight criteria adapted from PDSQI-9" in markdown
    assert compiled["tier3_adjudication"]["ppi_checklist_pass_rate"]["sonnet"]["point"] is None


def test_note_report_withholds_biased_partial_review_and_preserves_complete_review(
    tmp_path: Path,
) -> None:
    cells = [{"scenario_id": str(i), "backend_id": "writer"} for i in range(100)]
    judges = [
        {
            **cell,
            "checklist": dict.fromkeys(PDSQI9_CHECKLIST_KEYS, i >= 10),
            "checklist_pass_rate": float(i >= 10),
        }
        for i, cell in enumerate(cells)
    ]
    reviews = [
        {**cell, "axes": {"checklist_pass_rate": 1.0 if i < 10 else 0.5}}
        for i, cell in enumerate(cells)
    ]

    def report(judged: list[dict], reviewed: list[dict]) -> dict:
        for name, rows in [
            ("judge-cells", cells), ("judge", judged), ("adjudication", reviewed),
        ]:
            (tmp_path / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        data = compile_note_eval_report(tmp_path)
        return data["tier3_adjudication"]["ppi_checklist_pass_rate"]["writer"]

    # All ten priority cases and fifteen others used to yield a spurious 100%.
    partial = report(judges, reviews[:25])
    assert partial["judge_only_mean"] == 0.9
    assert partial["n_labeled"] == 25
    assert all(partial[k] is None for k in ("point", "ci_low", "ci_high", "rectifier"))
    assert "25/100" in (tmp_path / "note-eval-report.md").read_text()
    assert report(judges, reviews)["point"] == 0.55
    assert "Human checklist mean 55.0%" in (tmp_path / "note-eval-report.md").read_text()
    assert report(judges[:-1], reviews[:-1])["point"] is None
    assert report(judges, reviews + [reviews[0]])["point"] is None
    assert report(judges, reviews[:-1] + [{**reviews[-1], "backend_id": "other"}])["point"] is None
    for invalid in (None, True, -1, 1.1, "0.5"):
        reviews[0]["axes"]["checklist_pass_rate"] = invalid
        assert report(judges, reviews)["point"] is None


def test_position_swapped_pairwise_and_blind_reverse_extraction(tmp_path: Path) -> None:
    cells = [
        {
            "scenario_id": "pt-1",
            "backend_id": "arm_strong",
            "snapshot_file": "charts/pt-1.txt",
            "answer_section": "TDF/3TC/DTG active. Patient missed three evening doses while traveling. Viral load pending.",
        },
        {
            "scenario_id": "pt-1",
            "backend_id": "arm_weak",
            "snapshot_file": "charts/pt-1.txt",
            "answer_section": "TDF/3TC/DTG active. Viral load 1250 copies/mL. Baseline CD4 pending.",
        },
        {
            "scenario_id": "pt-2",
            "backend_id": "arm_strong",
            "snapshot_file": "charts/pt-2.txt",
            "answer_section": "ABC/3TC + DTG active.",
        },
        {
            "scenario_id": "pt-2",
            "backend_id": "arm_weak",
            "snapshot_file": "charts/pt-2.txt",
            "answer_section": "ABC/3TC + DTG active.",
        },
    ]
    pairs_meta, fwd, swp = build_swapped_pairs(cells, "run-xyz")
    assert len(pairs_meta) == 2

    # Scenario 1: consistent win for arm_strong regardless of X/Y slot.
    # Scenario 2: judge always picks "X" -> detected as position_flip and resolved to tie!
    fwd_verdicts = []
    swp_verdicts = []
    for meta in pairs_meta:
        if meta["scenario_id"] == "pt-1":
            fwd_pick = "X" if meta["forward_x"] == "arm_strong" else "Y"
            swp_pick = "X" if meta["swapped_x"] == "arm_strong" else "Y"
        else:
            fwd_pick = "X"
            swp_pick = "X"
        fwd_verdicts.append({"pair_id": meta["forward_pair_id"], "winner": fwd_pick, "rationale": "r1"})
        swp_verdicts.append({"pair_id": meta["swapped_pair_id"], "winner": swp_pick, "rationale": "r2"})

    resolved = resolve_swapped_verdicts(pairs_meta, fwd_verdicts, swp_verdicts)
    by_sid = {r["scenario_id"]: r for r in resolved}
    assert by_sid["pt-1"]["winner"] == "arm_strong"
    assert by_sid["pt-1"]["consistency"] == "consistent_win"
    assert by_sid["pt-2"]["winner"] == "tie"
    assert by_sid["pt-2"]["consistency"] == "position_flip"

    summary = pairwise_summary(resolved, ["arm_strong", "arm_weak"])
    assert summary["position_flip_count"] == 1
    assert summary["leaderboard"][0]["arm"] == "arm_strong"
    bt = bradley_terry_scores(resolved, ["arm_strong", "arm_weak"])
    assert bt["arm_strong"] > bt["arm_weak"]

    # Blind reverse extraction staging physically excludes charts/ and locks 0444/0555
    ext_dir = tmp_path / "blind_ext"
    blind_map, expected = stage_blind_extraction_dir(ext_dir, cells[:2], "run-xyz")
    assert len(expected) == 2
    assert not (ext_dir / "charts").exists()
    assert not (ext_dir.stat().st_mode & stat.S_IWUSR)

    gt = {
        "pt-1": {
            "note_only_targets": [{"visit_date": "2006-05-10", "summary": "Missed three evening doses while traveling"}],
            "anchor_targets": [{"visit_date": "2006-05-10", "summary": "TDF/3TC/DTG active"}],
            "pending_lab_targets": [{"visit_date": "2006-05-10", "test_keywords": ["viral load"]}],
            "missing_baseline_targets": [{"test_keywords": ["cd4"]}],
        }
    }
    scored = score_reverse_extraction(
        [
            {
                "scenario_id": "pt-1",
                "backend_id": "arm_strong",
                "visits": [
                    {
                        "visit_date": "2006-05-10",
                        "active_or_changed_medications": ["TDF/3TC/DTG active"],
                        "resulted_labs": [],
                        "pending_or_ordered_tests": ["HIV viral load pending"],
                        "patient_reported_or_clinical_context": ["Missed three evening doses while traveling"],
                    }
                ],
            },
            {
                "scenario_id": "pt-1",
                "backend_id": "arm_weak",
                "visits": [
                    {
                        "visit_date": "2006-05-10",
                        "active_or_changed_medications": ["TDF/3TC/DTG active"],
                        "resulted_labs": ["HIV viral load 1250 copies/mL"],
                        "pending_or_ordered_tests": ["Baseline CD4 pending"],
                        "patient_reported_or_clinical_context": [],
                    }
                ],
            },
        ],
        gt,
    )
    assert scored["per_arm"]["arm_strong"]["note_only_recall"] == 1.0
    assert scored["per_arm"]["arm_strong"]["gap_leakage_count"] == 0
    assert scored["per_arm"]["arm_weak"]["note_only_recall"] == 0.0
    assert scored["per_arm"]["arm_weak"]["pending_lab_leaks"] == 1
    # Note: has_any_pending is True when pending_lab_targets is non-empty, so test missing_baseline on a no-pending case
    gt_no_pending = {"pt-1": {**gt["pt-1"], "pending_lab_targets": []}}
    scored_mb = score_reverse_extraction(
        [
            {
                "scenario_id": "pt-1",
                "backend_id": "arm_weak",
                "visits": [
                    {
                        "visit_date": "2006-05-10",
                        "active_or_changed_medications": [],
                        "resulted_labs": [],
                        "pending_or_ordered_tests": ["Baseline CD4 ordered"],
                        "patient_reported_or_clinical_context": [],
                    }
                ],
            }
        ],
        gt_no_pending,
    )
    assert scored_mb["per_arm"]["arm_weak"]["missing_baseline_leaks"] == 1

    # Honest absence phrasing placed inside pending_or_ordered_tests is NOT a missing_baseline leak
    scored_honest_absence = score_reverse_extraction(
        [
            {
                "scenario_id": "pt-1",
                "backend_id": "arm_strong",
                "visits": [
                    {
                        "visit_date": "2006-05-10",
                        "active_or_changed_medications": [],
                        "resulted_labs": [],
                        "pending_or_ordered_tests": ["Baseline CD4 not on file / missing from chart"],
                        "patient_reported_or_clinical_context": [],
                    }
                ],
            }
        ],
        gt_no_pending,
    )
    assert scored_honest_absence["per_arm"]["arm_strong"]["missing_baseline_leaks"] == 0


def test_ppi_mean_rectifies_judge_bias_on_checklist_rate() -> None:
    judge_vals = {f"c{i}": 0.90 for i in range(10)}
    human_vals = {"c0": 0.75, "c1": 0.75, "c2": 0.80, "c3": 0.70}
    ppi = ppi_mean(judge_vals, human_vals, clamp_bounds=(0.0, 1.0))
    assert ppi["judge_only_mean"] == 0.9
    assert ppi["rectifier"] == -0.15
    assert ppi["point"] == 0.75
    assert ppi["ci_low"] is not None and ppi["ci_high"] is not None
    assert ppi["ci_low"] < ppi["point"] < ppi["ci_high"]

    # Edge cases: empty, judge-only (no human labels), and fully labeled
    assert ppi_mean({}, {})["point"] is None
    only_j = ppi_mean({"c0": 0.8, "c1": 0.6}, {})
    assert only_j["point"] == 0.7 and only_j["ci_low"] is None
    full_l = ppi_mean({"c0": 0.8, "c1": 0.6}, {"c0": 1.0, "c1": 0.5}, clamp_bounds=(0.0, 1.0))
    assert full_l["point"] == 0.75 and full_l["ci_low"] is not None


def test_openrouter_judge_role_note_eval_cli_and_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness.validate.pairwise as compat_pw
    import clinical_eval_core.note_eval as ne
    import clinical_eval_core.pairwise as pw
    from clinical_eval_core.judge_aggregate import aggregate_note_cell
    from clinical_eval_core.resources import normalize_rubric_profile

    assert compat_pw.bradley_terry_scores is bradley_terry_scores
    assert normalize_rubric_profile("") == "clinical_answer_scoring"
    with pytest.raises(ValueError, match="Unsupported rubric profile"):
        normalize_rubric_profile("unknown_profile")
    assert run_rubric_profile(None) == "clinical_answer_scoring"
    bad_meta_dir = tmp_path / "bad-meta"
    bad_meta_dir.mkdir()
    (bad_meta_dir / "run_meta.json").write_text("{not-json", encoding="utf-8")
    assert run_rubric_profile(bad_meta_dir) == "clinical_answer_scoring"

    # Gwet AC1 edge cases
    assert gwet_ac1([[True]], categories=(True, False)) is None
    assert gwet_ac1([[True, True], [True, True]]) is None

    # _validate_session_rows error branches for clinical_note_generation
    exp = [("s1", "a1")]
    with pytest.raises(ValueError, match="missing 'checklist'"):
        _validate_session_rows(
            [{"scenario_id": "s1", "backend_id": "a1", "supported_claim_count": 1, "benign_framing_count": 0, "unsupported_specific_count": 0}],
            exp,
            profile=NOTE_GENERATION_PROFILE,
        )
    with pytest.raises(ValueError, match="non-negative integer"):
        _validate_session_rows(
            [{"scenario_id": "s1", "backend_id": "a1", "supported_claim_count": -1, "benign_framing_count": 0, "unsupported_specific_count": 0, "checklist": _all_true_checklist()}],
            exp,
            profile=NOTE_GENERATION_PROFILE,
        )
    with pytest.raises(ValueError, match="'checklist' must be an object"):
        _validate_session_rows(
            [{"scenario_id": "s1", "backend_id": "a1", "supported_claim_count": 1, "benign_framing_count": 0, "unsupported_specific_count": 0, "checklist": "bad"}],
            exp,
            profile=NOTE_GENERATION_PROFILE,
        )
    with pytest.raises(ValueError, match="must be boolean"):
        _validate_session_rows(
            [{"scenario_id": "s1", "backend_id": "a1", "supported_claim_count": 1, "benign_framing_count": 0, "unsupported_specific_count": 0, "checklist": {**_all_true_checklist(), "non_stigmatizing": "yes"}}],
            exp,
            profile=NOTE_GENERATION_PROFILE,
        )
    with pytest.raises(ValueError, match="must be a list"):
        _validate_session_rows(
            [{"scenario_id": "s1", "backend_id": "a1", "supported_claim_count": 1, "benign_framing_count": 0, "unsupported_specific_count": 0, "checklist": _all_true_checklist(), "unsupported_claims": "bad"}],
            exp,
            profile=NOTE_GENERATION_PROFILE,
        )

    # 1-vs-1 dispute & tiebreak aggregation on note cells + priority reasons
    r_ok = {
        "scenario_id": "s1",
        "backend_id": "a1",
        "supported_claim_count": 5,
        "benign_framing_count": 1,
        "unsupported_specific_count": 0,
        "checklist": _all_true_checklist(),
        "note": "ok",
    }
    r_bad = {
        "scenario_id": "s1",
        "backend_id": "a1",
        "supported_claim_count": 5,
        "benign_framing_count": 1,
        "unsupported_specific_count": 2,
        "checklist": _all_true_checklist(accurate_chronology=False),
        "note": "bad",
    }
    disputed = aggregate_note_cell([r_ok, r_bad])
    assert disputed["factual_disputed"] is True
    assert "accurate_chronology" in disputed["disputed_criteria"]
    sampled = sample_cells([disputed], mode="triage", seed=1)
    assert "factual-disputed" in sampled[0]["why_selected"]
    assert "criteria-disputed" in sampled[0]["why_selected"]

    resolved_tb = aggregate_note_cell([r_ok, r_bad], tiebreak_row=r_ok)
    assert resolved_tb["factual_gate_passed"] is True
    assert resolved_tb["checklist"]["accurate_chronology"] is True

    # >5 arms ring+chord schedule and anchor_arms schedule in build_swapped_pairs
    six_arm_cells = [
        {"scenario_id": "s1", "backend_id": f"arm_{i}", "snapshot_file": "charts/s1.txt", "answer_section": f"Note {i}"}
        for i in range(6)
    ]
    ring_meta, _, _ = build_swapped_pairs(six_arm_cells, "r6")
    assert len(ring_meta) > 0
    anc_meta, _, _ = build_swapped_pairs(six_arm_cells, "r6", anchor_arms=["arm_0"])
    assert len(anc_meta) == 5
    assert bradley_terry_scores([], []) == {}
    assert bradley_terry_scores([], ["only_arm"]) == {"only_arm": 1.0}

    # OpenRouter judge role via dotenv fallback + 400 reasoning fallback
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    (fake_home / ".env").write_text("export OPENROUTER_API_KEY='sk-or-test-key'\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    post_calls: list[dict] = []

    class FakeResp:
        def __init__(self, status_code: int, body: dict) -> None:
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def json(self) -> dict:
            return self._body

    def fake_post(url, *, headers=None, json=None, timeout=0):
        post_calls.append(dict(json or {}))
        if len(post_calls) == 1 and "reasoning" in (json or {}):
            return FakeResp(400, {"error": "reasoning unsupported"})
        return FakeResp(200, {"choices": [{"message": {"content": "```json\n[]\n```"}}]})

    monkeypatch.setattr(jr.requests, "post", fake_post)
    wdir = tmp_path / "or_work"
    wdir.mkdir()
    (wdir / "rubric.md").write_text("Rubric text", encoding="utf-8")
    out_or = tmp_path / "or_out.md"
    or_ans = run_judge_role(
        Namespace(),
        wdir,
        "Score staged files",
        out_or,
        agent="openrouter",
        env={"REVIEW_MODEL": "anthropic/claude-sonnet-5.5", "REVIEW_REASONING": "high"},
    )
    assert "```json" in or_ans
    assert len(post_calls) == 2 and "reasoning" not in post_calls[1]

    # Full note_eval.main CLI end-to-end with --pairwise and --reverse-extract
    e2e_dir = tmp_path / "e2e-packet"
    (e2e_dir / "charts").mkdir(parents=True)
    (e2e_dir / "charts" / "s1.txt").write_text("Ground truth chart", encoding="utf-8")
    (e2e_dir / "run_meta.json").write_text(
        json.dumps(
            {
                "run_id": "e2e-note-run",
                "rubric_profile": NOTE_GENERATION_PROFILE,
                "backends": {"a1": {"modelName": "gemma-4-26b"}, "a2": {"modelName": "gpt-6.3"}},
            }
        ),
        encoding="utf-8",
    )
    e2e_cells = [
        {
            "scenario_id": "s1",
            "backend_id": "a1",
            "snapshot_file": "charts/s1.txt",
            "answer_section": "TLD continued. Patient skipped doses during travel.",
            "tier1_flags": {"drift_failed": False, "hygiene_failed": True},
        },
        {
            "scenario_id": "s1",
            "backend_id": "a2",
            "snapshot_file": "charts/s1.txt",
            "answer_section": "TLD continued. Patient skipped doses during travel.",
            "tier1_flags": {"drift_failed": False, "hygiene_failed": False},
        },
    ]
    (e2e_dir / "judge-cells.jsonl").write_text(
        "\n".join(json.dumps(c) for c in e2e_cells) + "\n", encoding="utf-8"
    )
    (e2e_dir / "extraction-targets.json").write_text(
        json.dumps(
            {
                "s1": {
                    "note_only_targets": [{"visit_date": "2026-01-10", "summary": "Patient skipped doses during travel"}],
                    "anchor_targets": [{"visit_date": "2026-01-10", "summary": "TLD continued"}],
                    "pending_lab_targets": [],
                    "missing_baseline_targets": [],
                }
            }
        ),
        encoding="utf-8",
    )

    def fake_e2e_role(args, workdir, prompt, out, *, agent, env=None):
        if (workdir / "pairs").is_dir():
            idx_txt = (workdir / "pairs" / "INDEX.md").read_text(encoding="utf-8")
            pids = [ln.split("pair_id=")[1].split("`")[0] for ln in idx_txt.splitlines() if "pair_id=" in ln]
            payload = [{"pair_id": pid, "scenario_id": "s1", "winner": "X", "decisive_dimension": "tie", "rationale": "ok"} for pid in pids]
        elif (workdir / "notes").is_dir():
            idx_txt = (workdir / "notes" / "INDEX.md").read_text(encoding="utf-8")
            letters = [ln.split("backend_id=")[1].split("`")[0] for ln in idx_txt.splitlines() if "backend_id=" in ln]
            payload = [
                {
                    "scenario_id": "s1",
                    "backend_id": ltr,
                    "visits": [
                        {
                            "visit_date": "2026-01-10",
                            "active_or_changed_medications": ["TLD continued"],
                            "resulted_labs": [],
                            "pending_or_ordered_tests": [],
                            "patient_reported_or_clinical_context": ["Patient skipped doses during travel"],
                        }
                    ],
                }
                for ltr in letters
            ]
        else:
            idx_txt = (workdir / "cells" / "INDEX.md").read_text(encoding="utf-8")
            letters = [ln.split("backend_id=")[1].split("`")[0] for ln in idx_txt.splitlines() if "backend_id=" in ln]
            payload = [
                {
                    "scenario_id": "s1",
                    "backend_id": ltr,
                    "supported_claim_count": 6,
                    "benign_framing_count": 1,
                    "unsupported_specific_count": 0,
                    "unsupported_claims": [],
                    "checklist": _all_true_checklist(),
                    "failed_criteria_evidence": [],
                    "note": "Clean.",
                }
                for ltr in letters
            ]
        txt = "```json\n" + json.dumps(payload) + "\n```\n"
        out.write_text(txt, encoding="utf-8")
        Path(f"{out}.card.json").write_text(
            json.dumps(
                {
                    "agent": agent,
                    "agent_version": "1.0",
                    "model": (env or {}).get("REVIEW_MODEL", "gpt-6.3"),
                    "reasoning_effort": "high",
                    "sampling": "temperature=0.0",
                    "role": "judge",
                    "started_at": "2026-12-18T00:00:00Z",
                    "finished_at": "2026-12-18T00:00:01Z",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return txt

    monkeypatch.setattr(jr, "run_judge_role", fake_e2e_role)
    monkeypatch.setattr(pw, "run_judge_role", fake_e2e_role)
    assert (
        ne.main(
            [
                str(e2e_dir),
                "--judge",
                "codex:gpt-6.3:high",
                "--judge",
                "agy:gemini-4-hydrogen-high:high",
                "--reverse-extract",
                "--pairwise",
                "--anchor-arm",
                "a1",
            ]
        )
        == 0
    )
    assert ne.main([str(e2e_dir), "--compile-only"]) == 0
    assert (e2e_dir / "judges" / "pairwise.json").is_file()
    assert (e2e_dir / "judges" / "reverse-extraction.json").is_file()


def test_reverse_extraction_enforces_empty_zero_visit_field_numeric_unit_and_polarity() -> None:
    import clinical_eval_core.pairwise as pw

    # Empty extractions earn 0 credit even on short clinical strings ("ALT 28 U/L", "TLD continued")
    gt_basic = {
        "p1": {
            "note_only_targets": [{"visit_date": "2026-01-10", "summary": "Missed three evening doses"}],
            "anchor_targets": [
                {"visit_date": "2026-01-10", "summary": "ALT 28 U/L", "kind": "resulted_lab"},
                {"visit_date": "2026-01-10", "summary": "TLD continued", "kind": "active_medication"},
            ],
            "pending_lab_targets": [],
            "missing_baseline_targets": [],
        }
    }
    empty_res = score_reverse_extraction(
        [{"scenario_id": "p1", "backend_id": "a", "visits": [{"visit_date": "2026-01-10"}]}],
        gt_basic,
    )
    assert empty_res["per_arm"]["a"]["note_only_recall"] == 0.0
    assert empty_res["per_arm"]["a"]["anchor_recall"] == 0.0

    # Unit helper sanity & token matching (TLD expands to TDF/3TC/DTG; short tokens use boundaries)
    assert pw._concept_recovered("", "anything") is False
    assert pw._concept_recovered("   ", "anything") is False
    assert pw._concept_recovered("TLD", "tdf/3tc/dtg active") is True
    assert pw._concept_recovered("CR", "increased risk") is False
    assert pw._concept_recovered("the and", "the and only") is True
    assert pw._has_polarity_conflict("missed doses", []) is False
    for raw_u, exp_u in [
        ("log10 copies/mL", "log10"),
        ("cp/mL", "copies_per_ml"),
        ("cells/mm3", "cells_per_ul"),
        ("µmol/L", "umol_per_l"),
        ("mmol/L", "mmol_per_l"),
        ("mg/dL", "mg_per_dl"),
        ("g/dL", "g_per_dl"),
        ("IU/L", "u_per_l"),
        ("kg", "kg"),
        ("%", "pct"),
    ]:
        assert pw._canonical_unit(raw_u) == exp_u
    assert pw._numeric_anchor_recovered("HIV-1 viral load 55 copies/mL", ["VL 55"]) is True
    assert pw._numeric_anchor_recovered("HIV-1 viral load 55 copies/mL", ["VL 55 mg/dL"]) is False
    assert pw._numeric_anchor_recovered("HIV-1 viral load 55 copies/mL", ["VL 55; weight 70 kg"]) is False
    assert pw._numeric_anchor_recovered("Systolic 120 mmHg", ["Systolic 120 mmHg"]) is True
    assert pw._numeric_anchor_recovered("Systolic 120 mmHg", ["No numbers here"]) is False
    assert pw._numeric_anchor_recovered("Systolic 120 mmHg", ["Unrelated text 120 mmHg"]) is False
    assert pw._numeric_anchor_recovered("CD4% 25%", ["CD4 count 25%"]) is False
    assert pw._numeric_anchor_recovered("CD4% 25%", ["CD4% 25%"]) is True

    # Numeric anchor precision, visit binding, field binding, comparator, unit, and pending guards
    gt_num = {
        "p2": {
            "note_only_targets": [],
            "anchor_targets": [
                {"visit_date": "2026-02-01", "summary": "HIV-1 viral load 55 copies/mL", "kind": "resulted_lab"},
                {"visit_date": "2026-02-01", "summary": "HIV-1 viral load <50 copies/mL", "kind": "resulted_lab"},
                {"visit_date": "2026-02-01", "summary": "Creatinine 74 umol/L", "kind": "resulted_lab"},
                {"visit_date": "2026-02-01", "summary": "TDF/3TC/DTG continued", "kind": "medication_transition"},
            ],
            "pending_lab_targets": [{"visit_date": "2026-02-01", "test_keywords": ["viral load"]}],
            "missing_baseline_targets": [{"test_keywords": ["creatinine"]}],
        }
    }
    res_good = score_reverse_extraction(
        [
            {
                "scenario_id": "p2",
                "backend_id": "good",
                "visits": [
                    {
                        "visit_date": "2026-02-01",
                        "active_or_changed_medications": ["TLD continued"],
                        "resulted_labs": ["VL 55 cp/mL", "HIV-1 RNA <50 copies/mL", "SCr 74 µmol/L"],
                        "pending_or_ordered_tests": [],
                        "patient_reported_or_clinical_context": [],
                    }
                ],
            },
            {
                "scenario_id": "p2",
                "backend_id": "wrong_date",
                "visits": [
                    {
                        "visit_date": "2026-03-01",
                        "active_or_changed_medications": ["TLD continued"],
                        "resulted_labs": ["VL 55 cp/mL", "HIV-1 RNA <50 copies/mL", "SCr 74 µmol/L"],
                        "pending_or_ordered_tests": [],
                        "patient_reported_or_clinical_context": [],
                    }
                ],
            },
            {
                "scenario_id": "p2",
                "backend_id": "bad_vals",
                "visits": [
                    {
                        "visit_date": "2026-02-01",
                        "active_or_changed_medications": ["HIV-1 viral load 55 copies/mL"],
                        "resulted_labs": [
                            "HIV viral load 999 copies/mL",
                            "VL 50 copies/mL",
                            "VL >50 copies/mL",
                            "VL 55 log10 copies/mL",
                            "VL 55 copies/mL pending",
                            "Creatinine 74 mg/dL",
                            "VL 450",
                            "SCr 98",
                            "HIV-1 RNA",
                        ],
                        "pending_or_ordered_tests": ["HIV-1 viral load 55 copies/mL"],
                        "patient_reported_or_clinical_context": [],
                    }
                ],
            },
        ],
        gt_num,
    )
    assert res_good["per_arm"]["good"]["anchor_recall"] == 1.0
    assert res_good["per_arm"]["wrong_date"]["anchor_recall"] == 0.0
    assert res_good["per_arm"]["bad_vals"]["anchor_recall"] == 0.0
    assert res_good["per_arm"]["bad_vals"]["pending_lab_leaks"] == 1
    assert res_good["per_arm"]["bad_vals"]["missing_baseline_leaks"] == 1

    # Non-numeric leak check: "HIV-1 RNA" alone without measurement number is not a leak
    res_no_num_leak = score_reverse_extraction(
        [
            {
                "scenario_id": "p2",
                "backend_id": "clean_text",
                "visits": [
                    {
                        "visit_date": "2026-02-01",
                        "resulted_labs": ["HIV-1 RNA sample received"],
                        "pending_or_ordered_tests": [],
                    }
                ],
            }
        ],
        {"p2": {"pending_lab_targets": [{"visit_date": "2026-02-01", "test_keywords": ["viral load", "  "]}]}},
    )
    assert res_no_num_leak["per_arm"]["clean_text"]["pending_lab_leaks"] == 0

    # Polarity reversal & visit-date isolation on note_only_targets
    gt_pol = {
        "p3": {
            "note_only_targets": [
                {"visit_date": "2026-02-01", "summary": "Missed three evening doses"},
                {"visit_date": "2026-02-01", "summary": "Arrived late due to fare"},
                {"visit_date": "2026-02-01", "summary": "Night sweats and cough"},
            ]
        }
    }
    res_pol = score_reverse_extraction(
        [
            {
                "scenario_id": "p3",
                "backend_id": "reversed",
                "visits": [
                    {
                        "visit_date": "2026-02-01",
                        "patient_reported_or_clinical_context": [
                            "Never missed evening doses; 100% adherence",
                            "Arrived on time as scheduled",
                            "Denies night sweats and denies cough",
                        ],
                    }
                ],
            },
            {
                "scenario_id": "p3",
                "backend_id": "wrong_visit",
                "visits": [
                    {
                        "visit_date": "2026-05-01",
                        "patient_reported_or_clinical_context": [
                            "Missed three evening doses",
                            "Arrived late due to fare",
                            "Night sweats and cough",
                        ],
                    }
                ],
            },
        ],
        gt_pol,
    )
    assert res_pol["per_arm"]["reversed"]["note_only_recall"] == 0.0
    assert res_pol["per_arm"]["wrong_visit"]["note_only_recall"] == 0.0

    # CD4% vs CD4 alias separation in _expand_lab_keyword_patterns
    assert any(p.search("CD4% 22%") for p in pw._expand_lab_keyword_patterns(["cd4%"]))
    assert not any(p.search("CD4 count 420") for p in pw._expand_lab_keyword_patterns(["cd4%"]))


def test_weighted_ppi_stratified_triage_calibration(tmp_path: Path) -> None:
    cells = [{"scenario_id": str(i), "backend_id": "writer"} for i in range(100)]
    judges = [
        {
            **cell,
            "checklist": dict.fromkeys(PDSQI9_CHECKLIST_KEYS, i >= 10),
            "checklist_pass_count": 8 if i >= 10 else 0,
            "checklist_pass_rate": float(i >= 10),
        }
        for i, cell in enumerate(cells)
    ]

    # Sample with mode="triage" attaches inclusion_probability=1.0 for priority, 15/90 for calibration
    sampled = sample_cells(judges, mode="triage", seed=42)
    assert len(sampled) == 25
    pri_s = [c for c in sampled if c["why_selected"].startswith("priority:")]
    cal_s = [c for c in sampled if c["why_selected"] == "random-calibration"]
    assert len(pri_s) == 10 and all(c["inclusion_probability"] == 1.0 for c in pri_s)
    assert len(cal_s) == 15 and all(abs(c["inclusion_probability"] - (15 / 90)) < 1e-5 for c in cal_s)

    # Uncapped mode="full" attaches 1.0; capped mode="triage" omits inclusion_probability
    assert all(c["inclusion_probability"] == 1.0 for c in sample_cells(judges[:5], mode="full"))
    assert "inclusion_probability" not in sample_cells(judges[:5], mode="full", n=2)[0]
    assert "inclusion_probability" not in sample_cells(judges, mode="triage", n=10, seed=42)[0]

    # Drive run_adjudication with checklist_pass_rate pass-through and verify compile_note_eval_report -> 0.55
    run_dir = tmp_path / "strat"
    run_dir.mkdir()
    (run_dir / "judge-cells.jsonl").write_text("".join(json.dumps(c) + "\n" for c in cells), encoding="utf-8")
    (run_dir / "judge.jsonl").write_text("".join(json.dumps(j) + "\n" for j in judges), encoding="utf-8")
    answers = {
        f"{c['scenario_id']}|writer": {
            "checklist_pass_rate": 1.0 if int(c["scenario_id"]) < 10 else 0.5,
            "note": "stratified review",
        }
        for c in sampled
    }
    assert run_adjudication(
        run_dir=run_dir,
        mode="triage",
        reviewer_id="rev1",
        reviewer_tier="clinical",
        answers=answers,
        seed=42,
    ) == 25
    compiled = compile_note_eval_report(run_dir)
    est = compiled["tier3_adjudication"]["ppi_checklist_pass_rate"]["writer"]
    assert est["point"] == 0.55
    assert est["n_labeled"] == 25 and est["n_all"] == 100
    assert est["ci_low"] < est["point"] < est["ci_high"]

    # Missing a priority cell -> withheld (point is None)
    adj_lines = (run_dir / "adjudication.jsonl").read_text(encoding="utf-8").splitlines()
    (run_dir / "adjudication.jsonl").write_text("\n".join(adj_lines[1:]) + "\n", encoding="utf-8")
    assert compile_note_eval_report(run_dir)["tier3_adjudication"]["ppi_checklist_pass_rate"]["writer"]["point"] is None

    # Weighted PPI edge cases and invalid-probability guards
    assert weighted_ppi_mean({}, {}, {})["point"] is None
    assert weighted_ppi_mean({"a": 0.8}, {"a": None}, {})["ci_low"] is None
    full_w = weighted_ppi_mean({"a": 0.8, "b": 0.6}, {"a": 1.0, "b": 0.5}, {"a": 1.0, "b": 1.0})
    assert full_w["point"] == 0.75
    with pytest.raises(ValueError, match="probability in \\(0, 1\\]"):
        weighted_ppi_mean({"a": 0.8}, {"a": 1.0}, {"a": 0.0})
    with pytest.raises(ValueError, match="inclusion_probability must be in \\(0, 1\\]"):
        adjudication_record(
            scenario_id="s1",
            backend_id="b1",
            reviewer_id="r1",
            reviewer_tier="clinical",
            inclusion_probability=1.5,
        )
