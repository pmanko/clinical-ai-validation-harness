"""Tests for independent `clinical_eval_core.cohort_audit` verification."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from pathlib import Path

from clinical_eval_core.cohort_audit import audit_cohort, audit_patient


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _sample_patient_artifacts():
    truth = {
        "patient_id": "preview-demo-1",
        "background": {
            "social_context": [
                {
                    "fact_id": "soc-1",
                    "value": "Runs a lakeside bicycle kiosk.",
                    "known_to_clinic_from": "2024-02-01T09:00:00+03:00",
                },
                {
                    "fact_id": "soc-2",
                    "value": "Conceals diagnosis from his landlord and neighbours.",
                    "known_to_clinic_from": None,
                },
            ]
        },
        "conditions": [
            {"name": "Human immunodeficiency virus (HIV) disease", "known_from": "2024-01-01"}
        ],
        "treatment_timeline": [
            {
                "course_id": "rx-1",
                "drug_class": "art",
                "start_date": "2024-01-01",
                "template_original_date": "2024-01-01",
                "end_date": None,
            }
        ],
        "encounters": [
            {
                "encounter_id": "v01",
                "template_encounter_id": "enc-1",
                "encounter_type": "HIV Follow-up",
                "location": "Siaya Clinic",
                "start": "2024-01-01T09:00:00+03:00",
                "signed_at": "2024-01-01T17:00:00+03:00",
                "vitals": {"Weight (kg)": "60 kg"},
                "observations": [],
                "clinical_observations": {"missed_any_med_last_month": "no"},
                "disclosed_event_ids": [],
            },
            {
                "encounter_id": "v02",
                "template_encounter_id": "enc-2",
                "encounter_type": "HIV Follow-up",
                "location": "Siaya Clinic",
                "start": "2024-02-01T09:00:00+03:00",
                "signed_at": "2024-02-01T17:00:00+03:00",
                "vitals": {"Weight (kg)": "61 kg"},
                "observations": [],
                "clinical_observations": {"missed_any_med_last_month": "no"},
                "disclosed_event_ids": ["ev-1"],
            },
        ],
        "between_visit_events": [
            {
                "event_id": "ev-1",
                "kind": "access_barrier",
                "from_date": "2024-01-20",
                "until_date": "2024-01-21",
                "summary": "Heavy storm delayed bicycle parts delivery and he missed one tablet.",
                "actual_missed_doses": 1,
                "clinic_visibility": {
                    "disclosed": True,
                    "disclosed_at": "2024-02-01T09:00:00+03:00",
                    "disclosed_at_encounter_id": "v02",
                    "patient_report_summary": "He said he missed one evening when parts delivery ran late.",
                    "reason_reported": "parts delivery",
                    "reported_missed_doses": 1,
                },
            },
            {
                "event_id": "ev-2",
                "kind": "life_event",
                "from_date": "2024-01-25",
                "until_date": "2024-01-25",
                "summary": "Secretly borrowed tuition fees from his carpentry uncle.",
                "actual_missed_doses": 0,
                "clinic_visibility": {"disclosed": False},
            },
        ],
        "lab_events": [
            {
                "lab_id": "lab-1",
                "test_name": "HIV-1 viral load",
                "loinc_code": "20447-9",
                "ciel_code": "856",
                "collected_at": "2024-01-01T09:15:00+03:00",
                "received_at": "2024-01-22T08:00:00+03:00",
                "reported_value": 14500,
            }
        ],
        "discrepancies": [
            {
                "discrepancy_id": "disc-01",
                "encounter_id": "v02",
                "kind": "transcription_error",
                "variant": "altered",
                "target_layer": "note",
                "correct_number": 14500,
                "planted_number": 15400,
            }
        ],
    }
    structured = {
        "resourceType": "Bundle",
        "entry": [
            {"resource": {"resourceType": "Patient", "id": "preview-demo-1"}},
            {
                "resource": {
                    "resourceType": "Observation",
                    "id": "obs-1156",
                    "code": {
                        "coding": [{"code": "1156"}],
                        "text": "Any medication missed in last month",
                    },
                }
            },
        ],
    }

    def _with_notes(v1_note: str, v2_note: str) -> dict:
        b = copy.deepcopy(structured)
        for enc, txt in zip(truth["encounters"], (v1_note, v2_note), strict=True):
            b["entry"].append(
                {
                    "resource": {
                        "resourceType": "DocumentReference",
                        "subject": {"reference": "Patient/preview-demo-1"},
                        "date": enc["signed_at"],
                        "context": {"encounter": [{"reference": f"Encounter/{enc['template_encounter_id']}"}]},
                        "content": [{"attachment": {"data": _b64(txt)}}],
                    }
                }
            )
        return b

    v1 = "HIV Follow-up 2024-01-01. Viral load drawn and pending. Weight 60 kg."
    v2_ctrl = "HIV Follow-up 2024-02-01. Returned viral load 14,500 copies/mL. Weight 61 kg."
    v2_enr = (
        "HIV Follow-up 2024-02-01. Runs a lakeside bicycle kiosk. "
        "Patient reports missing 1 evening dose during late parts delivery. "
        "Returned viral load 14,500 copies/mL."
    )
    v2_alt = v2_enr.replace("14,500", "15,400")
    variants = {
        "control": _with_notes(v1, v2_ctrl),
        "enriched": _with_notes(v1, v2_enr),
        "altered": _with_notes(v1, v2_alt),
    }
    return truth, structured, variants


def test_audit_patient_passes_clean_records_and_catches_leaks_clocks_and_edits():
    truth, structured, variants = _sample_patient_artifacts()
    ok = audit_patient("demo-1", truth, structured, variants)
    assert ok["passed"], ok["errors"]
    assert ok["discrepancies_verified"] == 1
    assert ok["pending_vl_checks"] == 2
    assert ok["returned_vl_checks"] == 2

    # 1. Pending viral load leaked into v01 fails
    bad_vl = copy.deepcopy(variants)
    bad_vl["control"]["entry"][2]["resource"]["content"][0]["attachment"]["data"] = _b64(
        "HIV Follow-up 2024-01-01. Viral load 14,500 copies/mL."
    )
    res_vl = audit_patient("demo-1", truth, structured, bad_vl)
    assert not res_vl["passed"] and any("unreceived/future viral load" in e for e in res_vl["errors"])

    # 2. Private undisclosed fact leaked into enriched fails
    bad_priv = copy.deepcopy(variants)
    bad_priv["enriched"]["entry"][3]["resource"]["content"][0]["attachment"]["data"] = _b64(
        "HIV Follow-up 2024-02-01. Returned viral load 14,500 copies/mL. "
        "Borrowed tuition fees from his carpentry uncle."
    )
    res_priv = audit_patient("demo-1", truth, structured, bad_priv)
    assert not res_priv["passed"] and any("private-fact leak" in e for e in res_priv["errors"])

    # 3. Enriched disclosure leaked into control fails
    bad_ctrl = copy.deepcopy(variants)
    bad_ctrl["control"]["entry"][3]["resource"]["content"][0]["attachment"]["data"] = (
        variants["enriched"]["entry"][3]["resource"]["content"][0]["attachment"]["data"]
    )
    res_ctrl = audit_patient("demo-1", truth, structured, bad_ctrl)
    assert not res_ctrl["passed"] and any("private-fact leak" in e for e in res_ctrl["errors"])

    # 4. Altered note missing planted discrepancy fails
    bad_alt = copy.deepcopy(variants)
    bad_alt["altered"]["entry"][3]["resource"]["content"][0]["attachment"]["data"] = (
        variants["enriched"]["entry"][3]["resource"]["content"][0]["attachment"]["data"]
    )
    res_alt = audit_patient("demo-1", truth, structured, bad_alt)
    assert not res_alt["passed"] and any("transcription error" in e for e in res_alt["errors"])


def test_audit_cohort_verifies_manifest_and_writes_reports(tmp_path: Path):
    truth, structured, variants = _sample_patient_artifacts()
    for sub in ("private", "structured", "control", "enriched", "altered"):
        (tmp_path / sub).mkdir()
    files = {
        "private/inputs.json": {"rows": [{"template_id": "demo-1"}]},
        "private/demo-1.truth.json": truth,
        "structured/demo-1.fhir.json": structured,
        "control/demo-1.fhir.json": variants["control"],
        "enriched/demo-1.fhir.json": variants["enriched"],
        "altered/demo-1.fhir.json": variants["altered"],
    }
    manifest = {}
    for rel, payload in files.items():
        p = tmp_path / rel
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        manifest[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    out_dir = tmp_path / "audit-out"
    res = audit_cohort(tmp_path, out_dir=out_dir)
    assert res["passed"] and res["patients_passed"] == 1
    assert (out_dir / "cohort_audit.json").is_file()
    assert (out_dir / "cohort_audit.md").is_file()

    # CLI pass + manifest tamper failure + failure markdown rendering
    from clinical_eval_core.cohort_audit import main as audit_main

    assert audit_main([str(tmp_path), "--out", str(tmp_path / "cli-ok")]) == 0
    roster = tmp_path / "requested.csv"
    roster.write_text("template_id\ndemo-1\nmissing-2\n")
    assert audit_main([str(tmp_path), "--expected-cohort", str(roster)]) == 1
    external = audit_cohort(tmp_path, expected_ids=["missing-2"])
    assert external["missing_patients"] == ["missing-2"]
    assert external["unexpected_patients"] == ["demo-1"]
    assert external["patients_passed"] == 1 and not external["passed"]
    assert not audit_cohort(tmp_path, expected_ids=["demo-1"] * 2)["complete"]
    mp = tmp_path / "manifest.json"
    mp.unlink()
    partial = audit_cohort(tmp_path, out_dir=out_dir)
    assert partial["patients_passed"] == 1 and not partial["passed"]
    assert "invalid manifest" in (out_dir / "cohort_audit.md").read_text()
    mp.write_text("{}")
    assert not audit_cohort(tmp_path)["passed"]
    mp.write_text(json.dumps({"../outside": "invalid"}))
    broken = audit_cohort(tmp_path)
    assert any("Invalid manifest path" in e for e in broken["manifest_errors"])
    assert any("Unlisted patient" in e for e in broken["manifest_errors"])
    mp.write_text(json.dumps(manifest))
    note = tmp_path / "enriched/demo-1.fhir.json"
    original = note.read_bytes()
    note.unlink()
    broken = audit_cohort(tmp_path)
    assert broken["inventory_errors"] == ["demo-1: missing enriched"]
    assert broken["manifest_errors"] and not broken["passed"]
    note.write_text("not JSON")
    assert "unreadable" in audit_cohort(tmp_path)["inventory_errors"][0]
    note.write_bytes(original)
    (tmp_path / "structured/demo-1.fhir.json").write_text("{}", encoding="utf-8")
    assert audit_main([str(tmp_path), "--out", str(tmp_path / "cli-fail")]) == 1


def test_audit_patient_covers_error_branches_and_forward_encounters():
    from clinical_eval_core.cohort_audit import _extract_dose_counts, _parse_ts, render_markdown

    assert _parse_ts(None) is None
    assert _parse_ts("2024-01-01").tzinfo is not None
    assert _extract_dose_counts("Missed that tablet; missed two tablets; missed one or two tablets; denied missed 3 doses.") == {1, 2}

    truth, structured, variants = _sample_patient_artifacts()
    # Add a forward (non-template) encounter mapped via period + clinical_detail + invented_action
    fwd_enc = {
        "encounter_id": "v03",
        "template_encounter_id": None,
        "encounter_type": "HIV Follow-up",
        "location": "Siaya Clinic",
        "start": "2024-03-01T09:00:00+03:00",
        "end": "2024-03-01T09:30:00+03:00",
        "signed_at": "2024-03-01T17:00:00+03:00",
        "vitals": {},
        "observations": [],
        "clinical_observations": {"missed_any_med_last_month": "no"},
        "disclosed_event_ids": [],
        "clinical_detail": {
            "reason": "Treatment follow-up",
            "reported": "Routine check.",
            "assessment": "Continuing TLD.",
            "plan": "Continue TLD.",
        },
    }
    truth["encounters"].append(fwd_enc)
    truth["discrepancies"].append(
        {
            "discrepancy_id": "disc-02",
            "encounter_id": "v03",
            "kind": "invented_action",
            "variant": "altered",
            "target_layer": "note",
            "planted_value": "Pill count verified.",
        }
    )
    structured["entry"].append(
        {
            "resource": {
                "resourceType": "Encounter",
                "id": "preview-demo-1-visit-v03",
                "period": {"start": fwd_enc["start"], "end": fwd_enc["end"]},
            }
        }
    )
    for var, txt in (
        ("control", "HIV Follow-up 2024-03-01."),
        ("enriched", "HIV Follow-up 2024-03-01. Continuing TLD."),
        ("altered", "HIV Follow-up 2024-03-01. Continuing TLD. Pill count verified."),
    ):
        variants[var]["entry"].append(structured["entry"][-1])
        variants[var]["entry"].append(
            {
                "resource": {
                    "resourceType": "DocumentReference",
                    "subject": {"reference": "Patient/preview-demo-1"},
                    "date": fwd_enc["signed_at"],
                    "context": {"encounter": [{"reference": "Encounter/preview-demo-1-visit-v03"}]},
                    "content": [{"attachment": {"data": _b64(txt)}}],
                }
            }
        )
    ok = audit_patient("demo-1", truth, structured, variants)
    assert ok["passed"], ok["errors"]
    assert ok["discrepancies_verified"] == 2

    # Inject structural, form, clock, meta-disclosure, and count defects to verify all checks fire
    bad_t = copy.deepcopy(truth)
    bad_s = copy.deepcopy(structured)
    bad_v = copy.deepcopy(variants)
    bad_s["entry"][1]["resource"]["code"]["text"] = "Overall drug adherence in last month"
    bad_t["between_visit_events"].append(
        {
            "event_id": "gap-1",
            "kind": "treatment_interruption",
            "from_date": "2024-02-15",
            "until_date": "2024-02-20",
            "summary": "Ran out.",
            "clinic_visibility": {"disclosed": False},
        }
    )
    bad_s["entry"].append(
        {
            "resource": {
                "resourceType": "MedicationRequest",
                "id": "med-1",
                "dispenseRequest": {"validityPeriod": {"end": "2024-02-15"}},
            }
        }
    )
    bad_t["treatment_timeline"][0]["start_date"] = "2023-12-01"
    bad_v["control"]["entry"][2]["resource"]["content"][0]["attachment"]["data"] = _b64(
        "He did not mention his job. Poor monthly adherence. Missed 5 doses."
    )
    bad_v["enriched"]["entry"][3]["resource"]["content"][0]["attachment"]["data"] = _b64(
        "HIV Follow-up 2024-02-01. Weight 61 kg."
    )
    bad_v["altered"]["entry"][-1]["resource"]["content"][0]["attachment"]["data"] = _b64(
        "Wrong invented text."
    )
    fail = audit_patient("demo-1", bad_t, bad_s, bad_v)
    assert not fail["passed"]
    joined = "\n".join(fail["errors"])
    for needle in (
        "inverted CIEL:1156",
        "private runout",
        "backdated medication",
        "withheld/meta-disclosure",
        "reverses monthly",
        "ungrounded missed-dose count",
        "omits newly returned viral load",
        "invented_action",
    ):
        assert needle in joined, f"Expected {needle!r} in:\n{joined}"

    md = render_markdown(
        {
            "cohort_dir": "demo",
            "passed": False,
            "patients_passed": 0,
            "patient_count": 1,
            "manifest_files_checked": 1,
            "manifest_errors": [],
            "total_encounters": 3,
            "enrichment_changed_visits": 1,
            "shared_unchanged_visits": 1,
            "discrepancies_verified": 0,
            "discrepancies_expected": 2,
            "pending_vl_checks": 1,
            "returned_vl_checks": 1,
            "patients": {"demo-1": fail},
        }
    )
    assert "## Failures" in md and "inverted CIEL:1156" in md


def test_empty_cohort_cannot_pass_without_a_roster_or_manifest(tmp_path):
    result = audit_cohort(tmp_path)
    assert not result["complete"] and not result["passed"]
    assert result["inventory_errors"] and result["manifest_errors"]


def test_assigned_context_seed_does_not_flag_clinic_known_paraphrase():
    truth, structured, variants = _sample_patient_artifacts()
    truth["background"]["social_context"] = [
        {
            "fact_id": "assigned-context",
            "value": "Repairs neighbours' small appliances. Broad outline: fluctuating workshop income.",
            "known_to_clinic_from": None,
        },
        {
            "fact_id": "soc-01",
            "value": "Fixes radios, flat irons and electric kettles at a wooden bench.",
            "known_to_clinic_from": "2024-02-01T09:00:00+03:00",
        },
        {
            "fact_id": "soc-02",
            "value": "Borrowed tuition fees from his carpentry uncle.",
            "known_to_clinic_from": None,
        },
    ]
    variants["enriched"]["entry"][3]["resource"]["content"][0]["attachment"]["data"] = _b64(
        "HIV Follow-up 2024-02-01. Returned viral load 14,500 copies/mL. "
        "Patient repairs small appliances and works transporting timber."
    )
    variants["altered"]["entry"][3]["resource"]["content"][0]["attachment"]["data"] = _b64(
        "HIV Follow-up 2024-02-01. Returned viral load 15,400 copies/mL. "
        "Patient repairs small appliances and works transporting timber."
    )
    res_ok = audit_patient("demo-1", truth, structured, variants)
    assert res_ok["passed"], res_ok["errors"]

    # Private soc-02 must still trigger a leak if exposed
    bad_priv = copy.deepcopy(variants)
    bad_priv["enriched"]["entry"][3]["resource"]["content"][0]["attachment"]["data"] = _b64(
        "HIV Follow-up 2024-02-01. Returned viral load 14,500 copies/mL. "
        "Borrowed tuition fees from his carpentry uncle."
    )
    res_bad = audit_patient("demo-1", truth, structured, bad_priv)
    assert not res_bad["passed"] and any("private-fact leak" in e for e in res_bad["errors"])
