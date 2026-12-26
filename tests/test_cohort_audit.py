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
