"""Independent harness verification of exported synthetic HIV cohorts.

Reads only exported FHIR R4 bundles (`structured/`, `control/`, `enriched/`, `altered/`),
`manifest.json`, a patient roster, and `private/*.truth.json` without importing dataset-generator code.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

EAT = timezone(timedelta(hours=3))

_WITHHELD_META_RE = re.compile(
    r"\b(?:(?:did|does|do|has|had|was|is)\s+not|didn['’]t|doesn['’]t|never)\s+"
    r"(?:mention|share|tell|disclose|report|reveal|discuss)\w*\b|"
    r"\b(?:undisclosed|withheld|withholds|keeps?\s+private|kept\s+private)\b",
    re.IGNORECASE,
)
_POOR_MONTHLY_RE = re.compile(
    r"\b(?:poor|suboptimal|inadequate|low|non-?adheren\w*)\s+(?:\w+\s+){0,4}(?:month(?:ly)?|30[- ]day)",
    re.IGNORECASE,
)
_NEGATED_MISS_RE = re.compile(
    r"\b(?:no|zero|denied|denies|without|none)\s+(?:\w+\s+){0,3}missed\b",
    re.IGNORECASE,
)
_VL_NUM_RE = re.compile(
    r"\b(?:vl|viral\s+load)(?:\s+(?:of|is|was|result))?[\s:=<]*([\d,]+)\b(?!-)",
    re.IGNORECASE,
)
_COUNT_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "once": 1,
    "twice": 2,
    "thrice": 3,
}
_EXACT_MISS_RE = re.compile(
    r"\b(?:missed|missing|skipped|forgot(?:ten)?|forgetting)\s+"
    r"(?:(?:that\s+)?(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
    r"\s+(?:(?:evening|morning|daily)\s+)?(?:doses?|tablets?|pills?|evenings?|mornings?|nights?)"
    r"|(that)\s+(?:(?:evening|morning|night)(?:'s)?\s+)?(?:dose|tablet|pill)"
    r"|(?:(?:his|her|my|their|the|a)\s+)?(?:(?:tablet|dose|pill|it)\s+)?"
    r"(?:(once|twice|thrice)(?!\s+in a while)|(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+times?))\b"
    r"|\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+missed\s+(?:doses?|tablets?|pills?)\b",
    re.IGNORECASE,
)
_COMMON_WORDS = frozenset(
    {
        "about", "above", "access", "account", "action", "actions", "active", "added",
        "additional", "address", "adherence", "adherent", "adult", "advised", "after",
        "again", "against", "agreed", "ahead", "almost", "alone", "along", "already",
        "although", "always", "among", "another", "answer", "antiretroviral", "appointment",
        "appointments", "april", "around", "arrange", "arranged", "arrangement", "arrival",
        "arrived", "asked", "asking", "assess", "assessed", "assessment", "attend",
        "attendance", "attended", "attending", "august", "available", "awaiting", "based",
        "baseline", "became", "because", "become", "becomes", "before", "began", "begin",
        "behind", "being", "below", "beside", "better", "between", "beyond", "blood",
        "booked", "bottle", "bottles", "bring", "brought", "called", "cannot", "carried",
        "carries", "carry", "carrying", "cause", "caused", "cells", "change", "changed",
        "changes", "changing", "chart", "check", "checked", "checking", "chronic",
        "clarified", "clarify", "class", "clear", "clearly", "clinic", "clinical",
        "clinically", "clinician", "close", "closed", "closing", "collect", "collected",
        "collection", "combination", "comes", "coming", "common", "complete", "completed",
        "completion", "complaint", "complaints", "comprehensive", "concern", "concerns",
        "condition", "conditions", "confirm", "confirmed", "conflicting", "consistent",
        "contact", "container", "context", "continue", "continued", "continues",
        "continuing", "continuity", "control", "copies", "cotrimoxazole", "could",
        "counsel", "counseled", "counseling", "counselled", "counselling", "count",
        "county", "couple", "course", "courses", "creatinine", "criteria", "current",
        "currently", "daily", "dated", "dates", "december", "decided", "decision",
        "decisions", "delay", "delayed", "denied", "denies", "described", "describes",
        "detail", "details", "diagnosis", "different", "direct", "directly", "disclosed",
        "disclosure", "discuss", "discussed", "discussion", "disease", "dispense",
        "dispensed", "dispensing", "documented", "dolutegravir", "doses", "dosing",
        "double", "doubling", "drawn", "drugs", "duration", "during", "earlier", "early",
        "effects", "either", "encourage", "encouraged", "encounter", "ended", "ending",
        "enough", "enrolled", "episode", "established", "evaluation", "evening", "evenings",
        "event", "events", "every", "everyone", "evidence", "exact", "exam", "examination",
        "excluded", "existing", "expected", "experienced", "explain", "explained",
        "february", "feeling", "fewer", "field", "finding", "findings", "finish",
        "finished", "first", "fixed", "follow", "followed", "following", "forgot",
        "forgotten", "found", "friday", "fumarate", "further", "future", "general",
        "generally", "given", "giving", "going", "guidance", "habit", "habits", "having",
        "health", "helps", "hemoglobin", "history", "hours", "however", "human",
        "immunodeficiency", "important", "include", "included", "includes", "including",
        "incomplete", "infection", "information", "initial", "initiated", "initiation",
        "instead", "intake", "intermittent", "interrupted", "interruption", "interval",
        "isoniazid", "issue", "issued", "issues", "january", "keeping", "keeps", "kenya",
        "kenyan", "known", "labelled", "laboratory", "lamivudine", "lapse", "lapses",
        "large", "lasted", "later", "latest", "leave", "leaves", "leaving", "length",
        "level", "likely", "linked", "listed", "little", "living", "local", "location",
        "longer", "looking", "lower", "making", "manage", "managed", "management", "march",
        "margin", "matter", "means", "meant", "measure", "measured", "medical",
        "medication", "medications", "medicine", "medicines", "mention", "mentioned",
        "middle", "might", "mild", "missed", "misses", "missing", "monday", "monitor",
        "monitoring", "month", "monthly", "months", "morning", "mornings", "mostly",
        "mouth", "moved", "moving", "named", "national", "needed", "needs", "negative",
        "neither", "never", "night", "nights", "nobody", "normal", "noted", "notes",
        "nothing", "noticed", "november", "number", "observation", "observations",
        "observed", "occasional", "occasionally", "occurred", "october", "often", "older",
        "ongoing", "onset", "order", "ordered", "orders", "ordinary", "original", "other",
        "others", "otherwise", "outpatient", "overall", "oximeter", "oxygen", "packet",
        "particular", "particularly", "passed", "patient", "patients", "pathway", "pattern",
        "pending", "people", "period", "periods", "person", "personal", "phase", "physical",
        "pills", "place", "placed", "plain", "plainly", "planned", "planning", "plans",
        "point", "points", "positive", "possible", "practical", "prefer", "prefers",
        "pregnancy", "pregnant", "prepare", "prepared", "prescribed", "prescription",
        "prescriptions", "present", "presents", "pressure", "prevent", "preventive",
        "previous", "previously", "prior", "private", "privately", "problem", "problems",
        "procedure", "procedures", "progress", "prophylaxis", "prospective", "provide",
        "provided", "pulmonary", "pulse", "quantity", "question", "questions", "quiet",
        "quite", "raised", "raises", "rather", "reach", "reached", "ready", "reason",
        "reasons", "receipt", "receive", "received", "receiving", "recent", "recently",
        "record", "recorded", "recording", "records", "referral", "referrals", "refill",
        "refills", "regimen", "regimens", "register", "regular", "regularly", "related",
        "released", "relevant", "remain", "remained", "remaining", "remains", "remember",
        "remembered", "remembers", "reminder", "reminders", "repeat", "repeated", "report",
        "reported", "reporting", "reports", "request", "requested", "require", "required",
        "requires", "resolved", "respect", "response", "responses", "restart", "restarted",
        "restarting", "result", "resulted", "results", "resume", "resumed", "resuming",
        "return", "returned", "returning", "returns", "review", "reviewed", "rifampicin",
        "rifapentine", "right", "risks", "routine", "running", "saturday", "saying",
        "schedule", "scheduled", "screen", "screened", "screening", "second", "section",
        "seeing", "seems", "selected", "selective", "sentence", "separate", "september",
        "serum", "settled", "seven", "several", "short", "should", "showed", "showing",
        "shows", "signed", "similar", "simple", "simply", "since", "single", "situation",
        "sixty", "skipped", "skipping", "sleeping", "slightly", "small", "social",
        "someone", "something", "sometimes", "sooner", "source", "space", "specific",
        "specified", "specimen", "specimens", "spoke", "spoken", "stable", "stage",
        "staging", "start", "started", "starting", "starts", "state", "stated", "states",
        "status", "stayed", "staying", "stays", "steadier", "steady", "steps", "still",
        "stopped", "stopping", "stored", "straight", "structured", "subject", "subjective",
        "subsequent", "suggest", "suggested", "suggests", "suited", "suits", "summary",
        "sunday", "supplied", "supplies", "supply", "support", "supported", "supporting",
        "suppressed", "suppression", "symptom", "symptoms", "system", "tablet", "tablets",
        "taken", "takes", "taking", "target", "temperature", "tenofovir", "terms", "tested",
        "testing", "tests", "their", "there", "therefore", "therapy", "these", "thing",
        "things", "think", "thinking", "third", "thirty", "those", "though", "thought",
        "three", "through", "thursday", "times", "timing", "today", "together", "total",
        "toward", "towards", "transient", "treat", "treated", "treatment", "tried", "tries",
        "trouble", "tuberculosis", "tuesday", "twelve", "twenty", "twice", "unable",
        "unclear", "unconfirmed", "under", "underlying", "understood", "unplanned",
        "unresolved", "unscheduled", "unspecified", "until", "unusual", "unwell", "update",
        "usual", "usually", "value", "values", "verified", "verify", "version", "viraemia",
        "viral", "virus", "visit", "visits", "vital", "vitals", "waiting", "wanted",
        "wants", "wednesday", "weekend", "weekends", "weekly", "weeks", "weight", "where",
        "whether", "which", "while", "whole", "without", "woman", "women", "would", "write",
        "written", "wrote", "years", "yesterday", "young",
    }
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if len(raw) == 10:
        return datetime.fromisoformat(f"{raw}T00:00:00+03:00")
    dt = datetime.fromisoformat(raw)
    return dt.replace(tzinfo=EAT) if dt.tzinfo is None else dt


def _distinct_terms(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{5,}", text.lower()) if w not in _COMMON_WORDS}


def _extract_dose_counts(text: str) -> set[int]:
    counts: set[int] = set()
    low = text.lower()
    for match in _EXACT_MISS_RE.finditer(low):
        if re.search(
            r"\b(?:no|not|never|without|denied|denies|roughly|about|around|approximately)\s+$",
            low[: match.start()],
        ):
            continue
        if re.match(
            r"\s+or\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|more)\b",
            low[match.end() :],
        ):
            continue
        tok = next(t for t in match.groups() if t)
        if tok == "that":
            counts.add(1)
        elif tok.isdigit():
            counts.add(int(tok))
        elif tok in _COUNT_WORDS:
            counts.add(_COUNT_WORDS[tok])
    return counts


def _encounter_map_from_structured(
    truth: dict[str, Any],
    structured: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Map `Encounter/<id>` in `structured` directly to `truth['encounters']` via period timestamps."""
    errors: list[str] = []
    by_period = {
        (enc["start"], enc.get("end")): enc for enc in truth["encounters"]
    }
    by_tmpl = {
        f"Encounter/{enc['template_encounter_id']}": enc
        for enc in truth["encounters"]
        if enc.get("template_encounter_id")
    }
    enc_by_ref: dict[str, dict[str, Any]] = dict(by_tmpl)
    for entry in structured.get("entry") or []:
        res = entry.get("resource") or {}
        if res.get("resourceType") != "Encounter":
            continue
        ref = f"Encounter/{res['id']}"
        if ref in enc_by_ref:
            continue
        period = res.get("period") or {}
        matched = by_period.get((period.get("start"), period.get("end")))
        if matched is None:
            errors.append(f"structured: Encounter {ref} does not match any truth encounter period")
        else:
            enc_by_ref[ref] = matched
    return enc_by_ref, errors


def _extract_bundle_notes(
    truth: dict[str, Any],
    structured: dict[str, Any],
    bundle: dict[str, Any],
    variant: str,
    enc_by_ref: dict[str, dict[str, Any]],
) -> tuple[dict[str, str], list[str]]:
    errors: list[str] = []
    base = [e for e in bundle.get("entry") or [] if e["resource"]["resourceType"] != "DocumentReference"]
    if base != (structured.get("entry") or []):
        errors.append(f"{variant}: non-DocumentReference FHIR resources differ from structured bundle")
    docs = [e["resource"] for e in bundle.get("entry") or [] if e["resource"]["resourceType"] == "DocumentReference"]
    if len(docs) != len(truth["encounters"]):
        errors.append(
            f"{variant}: expected {len(truth['encounters'])} DocumentReference resources, found {len(docs)}"
        )
    notes: dict[str, str] = {}
    for doc in docs:
        refs = (doc.get("context") or {}).get("encounter") or []
        ref = refs[0].get("reference") if refs else None
        enc = enc_by_ref.get(ref or "")
        if enc is None:
            errors.append(f"{variant}: DocumentReference references unknown encounter {ref!r}")
            continue
        if doc.get("subject", {}).get("reference") != f"Patient/{truth['patient_id']}":
            errors.append(f"{variant} {enc['encounter_id']}: wrong DocumentReference subject")
        if doc.get("date") != enc["signed_at"]:
            errors.append(f"{variant} {enc['encounter_id']}: DocumentReference date != signed_at")
        raw_b64 = ((doc.get("content") or [{}])[0].get("attachment") or {}).get("data") or ""
        try:
            text = base64.b64decode(raw_b64, validate=True).decode("utf-8").strip()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{variant} {enc['encounter_id']}: invalid base64 note ({exc})")
            continue
        if not text:
            errors.append(f"{variant} {enc['encounter_id']}: empty note attachment")
        notes[enc["encounter_id"]] = text
    return notes, errors


def audit_patient(
    patient_key: str,
    truth: dict[str, Any],
    structured: dict[str, Any],
    variants: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Run independent harness checks on one patient's 4 exported FHIR bundles vs truth.json."""
    errors: list[str] = []
    enc_by_ref, map_errs = _encounter_map_from_structured(truth, structured)
    errors.extend(map_errs)
    notes_by_variant: dict[str, dict[str, str]] = {}
    for variant in ("control", "enriched", "altered"):
        notes, b_errs = _extract_bundle_notes(
            truth, structured, variants[variant], variant, enc_by_ref
        )
        notes_by_variant[variant] = notes
        errors.extend(b_errs)

    # 1. Structured FHIR integrity: CIEL:1156 label hygiene and no private runout / backdated orders
    resources = [e["resource"] for e in structured.get("entry") or []]
    for res in resources:
        if res["resourceType"] == "Observation":
            codings = (res.get("code") or {}).get("coding") or []
            if any(c.get("code") == "1156" for c in codings):
                if "overall drug adherence" in str((res.get("code") or {}).get("text") or "").lower():
                    errors.append(f"structured: inverted CIEL:1156 label on {res.get('id')}")
    private_runouts = {
        ev["from_date"]
        for ev in truth.get("between_visit_events") or []
        if ev.get("kind") == "treatment_interruption"
        and not (ev.get("clinic_visibility") or {}).get("disclosed")
    }
    for res in resources:
        if res["resourceType"] == "MedicationRequest":
            end_dt = ((res.get("dispenseRequest") or {}).get("validityPeriod") or {}).get("end")
            if end_dt and end_dt in private_runouts:
                errors.append(
                    f"structured: MedicationRequest {res.get('id')} leaks private runout end {end_dt}"
                )
    for course in truth.get("treatment_timeline") or []:
        orig = str(course.get("template_original_date") or "")[:10]
        start = str(course.get("start_date") or "")[:10]
        if orig and start and start < orig:
            errors.append(f"truth: backdated medication {course.get('course_id')} ({start} < {orig})")

    # 2. Per-visit checks: intended diffs, lab-clock gating, private facts, monthly polarity
    encounters = truth["encounters"]
    bg_social = (truth.get("background") or {}).get("social_context") or []
    events = truth.get("between_visit_events") or []
    labs = truth.get("lab_events") or []
    disc_by_eid = {
        d["encounter_id"]: d
        for d in truth.get("discrepancies") or []
        if d.get("variant") == "altered" and d.get("target_layer") == "note"
    }

    enrichment_changed = 0
    shared_unchanged = 0
    discrepancies_verified = 0
    pending_vl_checks = 0
    returned_vl_checks = 0

    for idx, enc in enumerate(encounters):
        eid = enc["encounter_id"]
        signed = _parse_ts(enc["signed_at"])
        prev_signed = _parse_ts(encounters[idx - 1]["signed_at"]) if idx > 0 else None
        assert signed is not None

        c_text = notes_by_variant["control"].get(eid, "")
        e_text = notes_by_variant["enriched"].get(eid, "")
        a_text = notes_by_variant["altered"].get(eid, "")

        # Intended diff check between control and enriched
        has_new_social = any(
            (ktc := _parse_ts(s.get("known_to_clinic_from"))) is not None
            and ktc <= signed
            and (prev_signed is None or ktc > prev_signed)
            for s in bg_social
        )
        has_enrichment = bool(enc.get("disclosed_event_ids") or enc.get("clinical_detail") or has_new_social)
        if not has_enrichment:
            if c_text != e_text:
                errors.append(f"{eid}: control and enriched notes differ despite identical visit evidence")
            else:
                shared_unchanged += 1
        elif c_text != e_text:
            enrichment_changed += 1

        # Intended diff check on altered copy
        if eid not in disc_by_eid:
            if a_text != e_text:
                errors.append(f"{eid}: altered note changed without a logged discrepancy")
        else:
            disc = disc_by_eid[eid]
            kind = disc.get("kind")
            if kind == "transcription_error":
                planted = str(disc["planted_number"])
                if a_text == e_text or planted not in a_text.replace(",", ""):
                    errors.append(f"{eid}: altered note missing planted transcription error {planted}")
                else:
                    discrepancies_verified += 1
            elif kind == "invented_action":
                if a_text != e_text.rstrip() + " " + disc["planted_value"]:
                    errors.append(f"{eid}: altered note does not match logged invented_action")
                else:
                    discrepancies_verified += 1
            else:
                if a_text == e_text or str(disc.get("planted_value", "")) not in a_text:
                    errors.append(f"{eid}: altered note missing logged discrepancy {disc.get('discrepancy_id')}")
                else:
                    discrepancies_verified += 1

        # Lab-clock gating (independent of dataset verifier)
        available_vls: set[int] = set()
        pending_vls: set[int] = set()
        interval_returned_vls: set[int] = set()
        for lab in labs:
            is_vl = lab.get("loinc_code") in {"20447-9", "25836-8"} or lab.get("ciel_code") == "856"
            if not is_vl or not isinstance(lab.get("reported_value"), (int, float)):
                continue
            col_dt = _parse_ts(lab.get("collected_at"))
            rec_dt = _parse_ts(lab.get("received_at"))
            val = int(round(float(lab["reported_value"])))
            if col_dt is None or rec_dt is None:
                continue
            if rec_dt <= signed:
                available_vls.add(val)
                if prev_signed is None or rec_dt > prev_signed:
                    interval_returned_vls.add(val)
            else:
                pending_vls.add(val)

        unavailable_only = pending_vls - available_vls
        for variant, txt in (("control", c_text), ("enriched", e_text)):
            if _WITHHELD_META_RE.search(txt):
                errors.append(f"{variant} {eid}: contains withheld/meta-disclosure phrasing")
            if (
                (enc.get("clinical_observations") or {}).get("missed_any_med_last_month") == "no"
                and _POOR_MONTHLY_RE.search(txt)
                and not _NEGATED_MISS_RE.search(txt)
            ):
                errors.append(f"{variant} {eid}: reverses monthly adherence='no' into poor adherence")

            quoted_vls = {
                int(m.replace(",", "")) for m in _VL_NUM_RE.findall(txt) if m.replace(",", "").isdigit()
            }
            leaked_vls = quoted_vls & unavailable_only
            if leaked_vls:
                errors.append(f"{variant} {eid}: leaks unreceived/future viral load {sorted(leaked_vls)}")
            if unavailable_only:
                pending_vl_checks += 1
            for ret_vl in interval_returned_vls:
                returned_vl_checks += 1
                if str(ret_vl) not in txt.replace(",", ""):
                    errors.append(f"{variant} {eid}: omits newly returned viral load {ret_vl}")

        # Private-fact & disclosure isolation
        allowed_counts_enriched: set[int] = set()
        allowed_terms_control = _distinct_terms(
            " ".join(
                [
                    enc.get("encounter_type", ""),
                    enc.get("location", ""),
                    (enc.get("clinical_detail") or {}).get("reason", ""),
                    *(c.get("name", "") for c in truth.get("conditions") or [] if (c.get("known_from") or "") <= enc["start"][:10]),
                    *(f"{k} {v}" for k, v in (enc.get("vitals") or {}).items()),
                    *(f"{o.get('label', '')} {o.get('answer', '')}" for o in enc.get("observations") or []),
                ]
            )
        )
        allowed_terms_enriched = set(allowed_terms_control)
        if detail := enc.get("clinical_detail"):
            allowed_terms_enriched |= _distinct_terms(
                " ".join([detail.get("reported", ""), detail.get("assessment", ""), detail.get("plan", "")])
            )
        private_phrases_control: list[str] = []
        private_phrases_enriched: list[str] = []

        has_other_social = any(s.get("fact_id") != "assigned-context" for s in bg_social)
        for soc in bg_social:
            if soc.get("fact_id") == "assigned-context" and has_other_social:
                continue
            ktc = _parse_ts(soc.get("known_to_clinic_from"))
            val = str(soc.get("value") or "")
            private_phrases_control.append(val)
            if ktc is not None and ktc <= signed:
                allowed_terms_enriched |= _distinct_terms(val)
            else:
                private_phrases_enriched.append(val)

        for ev in events:
            vis = ev.get("clinic_visibility") or {}
            is_disc_by_now = (
                bool(vis.get("disclosed"))
                and (d_dt := _parse_ts(vis.get("disclosed_at"))) is not None
                and d_dt <= signed
            )
            rep = str(vis.get("patient_report_summary") or "")
            reason = str(vis.get("reason_reported") or "")
            if is_disc_by_now:
                if isinstance(vis.get("reported_missed_doses"), int):
                    allowed_counts_enriched.add(vis["reported_missed_doses"])
                allowed_counts_enriched |= _extract_dose_counts(rep)
                if vis.get("disclosed_at_encounter_id") == eid:
                    allowed_terms_enriched |= _distinct_terms(f"{rep} {reason}")
                else:
                    private_phrases_enriched.extend(p for p in (rep, reason) if p)
                private_phrases_control.extend(p for p in (rep, reason) if p)
            else:
                private_phrases_control.append(str(ev.get("summary") or ""))
                private_phrases_enriched.append(str(ev.get("summary") or ""))
            private_phrases_control.append(str(ev.get("summary") or ""))

        for variant, txt, allowed_t, priv_list, allowed_cnts in (
            ("control", c_text, allowed_terms_control, private_phrases_control, set()),
            ("enriched", e_text, allowed_terms_enriched, private_phrases_enriched, allowed_counts_enriched),
        ):
            note_t = _distinct_terms(txt)
            for phrase in priv_list:
                priv_t = _distinct_terms(phrase) - allowed_t
                hits = priv_t & note_t
                if len(hits) >= 2:
                    errors.append(
                        f"{variant} {eid}: potential private-fact leak ({sorted(hits)[:4]})"
                    )
                    break
            note_counts = _extract_dose_counts(txt) - {0}
            if note_counts - allowed_cnts:
                errors.append(
                    f"{variant} {eid}: ungrounded missed-dose count {sorted(note_counts - allowed_cnts)}"
                )

    return {
        "patient_key": patient_key,
        "patient_id": truth["patient_id"],
        "encounters": len(encounters),
        "enrichment_changed_visits": enrichment_changed,
        "shared_unchanged_visits": shared_unchanged,
        "discrepancies_expected": len(disc_by_eid),
        "discrepancies_verified": discrepancies_verified,
        "pending_vl_checks": pending_vl_checks,
        "returned_vl_checks": returned_vl_checks,
        "passed": not errors,
        "errors": errors,
    }


def audit_cohort(
    cohort_dir: Path, *, out_dir: Path | None = None, expected_ids: list[str] | None = None
) -> dict[str, Any]:
    """Check inventory separately so partial runs still yield useful content findings."""
    manifest_errors: list[str] = []
    inventory_errors: list[str] = []
    manifest_path = cohort_dir / "manifest.json"
    manifest_count = 0
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or not manifest:
            raise ValueError
    except (OSError, ValueError):
        manifest_errors.append("Missing, empty or invalid manifest.json")
        manifest = {}

    for rel, expected_sha in manifest.items():
        target = cohort_dir / rel
        if Path(rel).is_absolute() or not target.resolve().is_relative_to(cohort_dir.resolve()):
            manifest_errors.append(f"Invalid manifest path: {rel}")
        elif not target.is_file():
            manifest_errors.append(f"Missing manifest file: {rel}")
        else:
            manifest_count += 1
            if _sha256_file(target) != expected_sha:
                manifest_errors.append(f"manifest checksum mismatch: {rel}")

    inputs = cohort_dir / "private/inputs.json"
    if expected_ids is None:
        try:
            rows = json.loads(inputs.read_text(encoding="utf-8"))["rows"]
            expected_ids = [row["template_id"] for row in rows]
        except (OSError, ValueError, TypeError, KeyError):
            inventory_errors.append("Cannot read requested patients from private/inputs.json")
            expected_ids = []
        if "private/inputs.json" not in manifest:
            manifest_errors.append("Unlisted roster: private/inputs.json")

    expected = {key for key in expected_ids if isinstance(key, str) and key.strip()}
    if not expected or len(expected) != len(expected_ids):
        inventory_errors.append("Expected a nonempty roster of distinct patient IDs")

    files: dict[str, dict[str, Path]] = {}
    for layer in ("private", "structured", "control", "enriched", "altered"):
        suffix = ".truth.json" if layer == "private" else ".fhir.json"
        for path in (cohort_dir / layer).glob("*" + suffix):
            key = path.name.removesuffix(suffix)
            if not path.resolve().is_relative_to(cohort_dir.resolve()):
                inventory_errors.append(f"{key}: file outside cohort")
                continue
            files.setdefault(key, {})[layer] = path
            if manifest and str(path.relative_to(cohort_dir)) not in manifest:
                manifest_errors.append(f"Unlisted patient file: {layer}/{path.name}")

    patients: dict[str, dict[str, Any]] = {}
    missing = sorted(expected - files.keys())
    unexpected = sorted(files.keys() - expected)
    for key, paths in sorted(files.items()):
        absent = {"private", "structured", "control", "enriched", "altered"} - paths.keys()
        if absent:
            inventory_errors.append(f"{key}: missing {', '.join(sorted(absent))}")
            continue
        try:
            data = {k: json.loads(path.read_text(encoding="utf-8")) for k, path in paths.items()}
            patients[key] = audit_patient(key, data.pop("private"), data.pop("structured"), data)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            inventory_errors.append(f"{key}: unreadable patient artifacts ({type(exc).__name__})")

    complete = not (missing or unexpected or inventory_errors or manifest_errors)
    passed_patients = sum(1 for row in patients.values() if row["passed"])
    summary = {
        "schema": "cohort-audit.v1",
        "cohort_dir": str(cohort_dir),
        "expected_patient_ids": sorted(expected),
        "missing_patients": missing,
        "unexpected_patients": unexpected,
        "inventory_errors": inventory_errors,
        "complete": complete,
        "passed": complete and passed_patients == len(patients) and bool(patients),
        "manifest_files_checked": manifest_count,
        "manifest_errors": manifest_errors,
        "patient_count": len(patients),
        "patients_passed": passed_patients,
        "total_encounters": sum(r["encounters"] for r in patients.values()),
        "enrichment_changed_visits": sum(r["enrichment_changed_visits"] for r in patients.values()),
        "shared_unchanged_visits": sum(r["shared_unchanged_visits"] for r in patients.values()),
        "discrepancies_verified": sum(r["discrepancies_verified"] for r in patients.values()),
        "discrepancies_expected": sum(r["discrepancies_expected"] for r in patients.values()),
        "pending_vl_checks": sum(r["pending_vl_checks"] for r in patients.values()),
        "returned_vl_checks": sum(r["returned_vl_checks"] for r in patients.values()),
        "patients": patients,
    }
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "cohort_audit.json").write_text(
            json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (out_dir / "cohort_audit.md").write_text(render_markdown(summary), encoding="utf-8")
    return summary


def render_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# Independent Cohort Audit (`clinical-eval-core`)",
        "",
        f"- **Target:** `{summary['cohort_dir']}`",
        f"- **Result:** {'PASS' if summary['passed'] else 'FAIL'} ({summary['patients_passed']}/{summary['patient_count']} patients)",
        f"- **Manifest checksums:** {summary['manifest_files_checked']} checked, {len(summary['manifest_errors'])} errors",
        f"- **Visits audited:** {summary['total_encounters']} ({summary['enrichment_changed_visits']} enriched diffs, {summary['shared_unchanged_visits']} shared control/enriched)",
        f"- **Discrepancies verified:** {summary['discrepancies_verified']}/{summary['discrepancies_expected']}",
        f"- **Lab-clock checks:** {summary['pending_vl_checks']} pending-VL isolation checks, {summary['returned_vl_checks']} returned-VL checks",
        "",
        "| Patient | Visits | Enriched diffs | Discrepancies | Status |",
        "| --- | --- | --- | --- | --- |",
    ]
    for key, row in summary["patients"].items():
        status = "PASS" if row["passed"] else f"FAIL ({len(row['errors'])})"
        lines.append(
            f"| `{key}` | {row['encounters']} | {row['enrichment_changed_visits']} | "
            f"{row['discrepancies_verified']}/{row['discrepancies_expected']} | {status} |"
        )
    if "complete" in summary:
        lines.extend(["", f"Inventory complete: {summary['complete']} ({len(summary['expected_patient_ids'])} requested)"])
        for name in ("missing_patients", "unexpected_patients", "inventory_errors", "manifest_errors"):
            for value in summary[name]:
                lines.append(f"- {name}: {value}")
    if any(not row["passed"] for row in summary["patients"].values()):
        lines.extend(["", "## Failures", ""])
        for key, row in summary["patients"].items():
            for err in row["errors"]:
                lines.append(f"- `{key}`: {err}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cohort_dir", type=Path, help="Exported cohort directory (e.g. build/cohort-v2)")
    parser.add_argument("--out", type=Path, default=None, help="Optional directory to write cohort_audit.json/md")
    parser.add_argument("--expected-cohort", type=Path, help="Original CSV roster with template_id column")
    args = parser.parse_args(argv)
    expected = None
    if args.expected_cohort:
        with args.expected_cohort.open(encoding="utf-8", newline="") as f:
            expected = [r.get("template_id", "") for r in csv.DictReader(f)]
    summary = audit_cohort(args.cohort_dir, out_dir=args.out, expected_ids=expected)
    print(
        f"[{'PASS' if summary['passed'] else 'FAIL'}] "
        f"{summary['patients_passed']}/{summary['patient_count']} content passes, "
        f"{len(summary['expected_patient_ids'])} requested, inventory complete={summary['complete']}, "
        f"{summary['discrepancies_verified']}/{summary['discrepancies_expected']} discrepancies, "
        f"{summary['pending_vl_checks']} pending-VL checks, "
        f"{summary['returned_vl_checks']} returned-VL checks"
    )
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
