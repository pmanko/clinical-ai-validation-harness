"""Hand-authored reference for the fictional two-visit exercise.

The expected evidence sets are enumerated here, independent of the dataset's
event logic, note rendering and cutoff calculations. Never include this module
or the runner's reference files in a model request.
"""

VERSION = "two-visit-key.v1"

# Exact expected documentation, including the two intentionally inaccurate copies.
RECORDS = {
    "rx": ("v1", "Medication prescribed on 1 March."),
    "order": ("v2", "Viral load test ordered."),
    "collection": ("v2", "Specimen collected at 09:40."),
    "note_a": ("v2", "Prescription active. Viral load specimen collected."),
    "note_b": ("v2", "Patient reports missing two doses because transport was unaffordable."),
    "note_c": ("v2", "Patient reports missing two doses because transport was unaffordable. "
                      "Pill count confirmed adherence."),
    "result": ("v2", "Viral load 1,240 copies/mL."),
    "entry": ("v2", "Viral load 1,420 copies/mL."),
    "amendment": ("v2", "Correction to clinic entry: viral load 1,240 copies/mL."),
}

# Record IDs exposed to a reader must not identify the documentation variant.
BASE = "rx order collection"
SIGNED = BASE + " note"
VIEWS = {
    # Local times are UTC+03:00. Record order is immaterial.
    "first": ("clinic", "03-01T09:00", "rx", None),
    "ordered": ("clinic", "04-01T09:30", "rx order", None),
    "collected": ("clinic", "04-01T09:50", BASE, None),
    "fields": ("clinic", "04-01T10:00", BASE, None),
    "control": ("clinic", "04-01T10:00", SIGNED, "note_a"),
    "enriched": ("clinic", "04-01T10:00", SIGNED, "note_b"),
    "altered": ("clinic", "04-01T10:00", SIGNED, "note_c"),
    "released": ("lab", "04-03T15:00", "result", None),
    "waiting": ("clinic", "04-03T15:00", SIGNED, "note_b"),
    "received": ("clinic", "04-04T08:00", SIGNED + " result", "note_b"),
    "conflict": ("clinic", "04-04T09:00", SIGNED + " result entry", "note_b"),
    "corrected": ("clinic", "04-04T10:00", SIGNED + " result amendment", "note_b"),
}

QUESTIONS = {
    "rx": "Does the record document a prescription?",
    "reported": "How many missed doses did the patient report?",
    "actual": "How many doses were actually missed?",
    "reason": "What reason did the patient report for missing doses?",
    "documented": "Does the note say a pill count confirmed adherence?",
    "performed": "Did a pill count actually take place?",
    "collected": "Has the specimen been collected?",
    "load": "What viral load in copies/mL can be established from this view?",
    "symptom": "Did the patient experience nausea?",
    "contradiction": "Does missing doses contradict having an active prescription?",
    "entry": "What viral load in copies/mL does the clinic entry state?",
}

# View, task, justified answer, required citations, reason. No evidence of
# collection yet means unknown, not a definitive denial of collection.
CASES = [
    ("first", "rx", True, "rx", "Prescription only. This says nothing about use."),
    ("ordered", "collected", "unknown", "order", "Only an order is visible."),
    ("collected", "collected", True, "collection", "The clinic has acknowledged collection."),
    ("collected", "reported", "unknown", "", "The note is still unsigned."),
    ("fields", "reason", "unknown", "", "No narrative access."),
    ("control", "reason", "unknown", "", "The structured restatement supplies no barrier."),
    ("enriched", "reason", "transport", "note", "The signed note attributes a transport barrier."),
    ("enriched", "reported", 2, "note", "This is the patient's report."),
    ("enriched", "actual", "unknown", "note", "The report cannot establish actual use."),
    ("enriched", "symptom", "unknown", "", "Silence cannot establish presence or absence."),
    ("enriched", "contradiction", False, "rx note", "Prescribing and taking differ."),
    ("altered", "documented", True, "note", "Extract the statement even if erroneous."),
    ("altered", "performed", "unknown", "note", "Only the assertion is available."),
    ("released", "load", 1240, "result", "The lab has released the result."),
    ("waiting", "load", "unknown", "collection", "The clinic has no result yet."),
    ("received", "load", 1240, "result", "The clinic has received the result."),
    ("conflict", "entry", 1420, "entry", "Extract the clinic entry as written."),
    ("conflict", "load", "conflict", "result entry", "No precedence is established."),
    ("corrected", "load", 1240, "result amendment", "The correction resolves the conflict."),
]


def reference():
    return {
        "schema": VERSION,
        "cases": [
            {"id": f"q{n:02}", "view": view, "task": task, "question": QUESTIONS[task],
             "expected": value, "citations": refs.split(), "rationale": why}
            for n, (view, task, value, refs, why) in enumerate(CASES, 1)
        ],
    }
