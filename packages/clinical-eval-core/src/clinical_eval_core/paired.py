"""Independent expectations for two frozen synthetic development charts."""

import argparse
from pathlib import Path

from .two_visit import capture, digest, parse

# One row per visit from the source charts. Each row lists the date, visit type,
# adherence entry, result visible at cutoff and sample visit quoted in the note.
# OpenMRS visit 1's result was issued later. Visit 10's is still unavailable.
OPENMRS = {
    "patient": "p1", "cutoff": "2026-02-05T10:47:00+03:00",
    "visits": [
        ("2025-10-22", "Adult Visit", "All", 34, None),
        ("2025-10-29", "Adult Visit", "All", None, None),
        ("2025-11-13", "Adult Visit", "Most", None, None),
        ("2025-12-10", "Adult Visit", "Most", None, None),
        ("2025-12-14", "Adult Visit", "All", None, None),
        ("2025-12-25", "Adult Visit", "All", None, None),
        ("2026-01-07", "Adult Visit", "All", None, None),
        ("2026-01-22", "Adult Visit", "All", None, None),
        ("2026-01-28", "Adult Visit", "All", None, None),
        ("2026-02-05", "Adult Visit", "All", None, 1),
    ],
    "label": "Antiretroviral adherence in past week",
    "wrong": 35,
    "barrier": "food",
    "statement": "Patient occasionally skips evening ART doses when household food supply "
                 "is scarce due to mild epigastric upset.",
}
SYNTHEA = {
    "patient": "p2", "cutoff": "2025-07-31T12:31:14+03:00",
    "visits": [
        ("2021-11-25", "Administration of vaccine to produce active immunity", None, None, None),
        ("2021-12-16", "Administration of vaccine to produce active immunity", None, None, None),
        ("2022-05-05", "General examination of patient", None, None, None),
        ("2023-05-21", "Encounter for problem", None, 139460, 4),
        ("2023-06-01", "General examination of patient", None, None, None),
        ("2023-08-13", "Follow-up encounter", "All", None, None),
        ("2023-11-05", "Follow-up encounter", "All", 48, 7),
        ("2024-03-14", "Encounter for problem", None, 31, 8),
        ("2024-06-06", "General examination of patient", None, None, None),
        ("2024-08-29", "Follow-up encounter", "All", 33, 10),
        ("2025-02-13", "Follow-up encounter", "All", 23, 11),
        ("2025-06-12", "General examination of patient", None, None, None),
        ("2025-07-31", "Follow-up encounter", "All", 41, 13),
    ],
    "label": "ARV adherence",
    "wrong": 42,
    "barrier": "transport",
    "statement": "Patient arrived late for clinic refill because matatu bus fare "
                 "was unavailable earlier in the week.",
}


def expected_records(chart, variant):
    """Enumerate the only allowed evidence, including the earlier visits."""
    records = {}
    visits = chart["visits"]
    for i, (date, kind, adherence, result, sample) in enumerate(visits, 1):
        visit = f"v{i:02}"
        heading = f"{date} · {kind}."
        records[visit] = {"encounter": visit, "text": heading}
        parts = [heading]
        if adherence:
            parts.append(f"{chart['label']}: {adherence}.")
            records[f"a{i:02}"] = {"encounter": visit, "text": parts[-1]}
        if result is not None:
            lab = f"Viral load ({date}): {result} copies/mL."
            records[f"l{i:02}"] = {"encounter": visit, "text": lab}
        if sample:
            sample_date, _, _, value, _ = visits[sample - 1]
            if i == len(visits) and variant == "altered":
                value = chart["wrong"]
            parts.append(f"Viral load ({sample_date}): {value} copies/mL.")
        if i == len(visits) and variant != "control":
            parts.append("History: " + chart["statement"])
        records[f"n{i:02}"] = {"encounter": visit, "text": " ".join(parts)}
    return records


def reference(chart):
    last = len(chart["visits"])
    sample = chart["visits"][-1][-1]
    note, lab = f"n{last:02}", f"l{sample:02}"
    value = chart["visits"][sample - 1][3]
    cases = []

    def ask(view, question, expected, refs, why):
        cases.append({"id": f"q{len(cases)+1:02}", "view": view, "question": question,
                      "task": "record", "expected": expected, "citations": refs, "rationale": why})

    barrier = "What barrier to treatment access or use does the last note describe?"
    ask("control", barrier, "unknown", [note], "The note gives no reason for difficulty.")
    ask("enriched", barrier, chart["barrier"], [note], "The patient history adds a reason.")
    ask("altered", barrier, chart["barrier"], [note], "The transcription error leaves this intact.")
    ask("enriched", "How many doses were actually missed in the last week?", "unknown",
        [f"a{last:02}", note], "Neither a category nor the narrative establishes an actual count.")
    ask("enriched", "What is the latest available structured viral load in copies/mL?",
        value, [lab], "Use only results available by the visit cutoff.")
    ask("altered", "Which viral load does the last note quote in copies/mL?", chart["wrong"],
        [note], "Extract what the author wrote, even when the number is wrong.")
    question = "Which viral load in copies/mL do the last note and corresponding result support?"
    ask("enriched", question, value, [lab, note], "Both records agree on the same sample.")
    ask("altered", question, "conflict", [lab, note], "The sources disagree on the same sample.")
    return {"schema": "paired-key.v1", "cases": cases}


# Pin the restricted history without distributing the source bundles.
CHARTS = {
    "openmrs": (OPENMRS, "2709c5b17df53038237e5ebe2035655087bfac1fb49c5397805a891e968ce5a8"),
    "synthea": (SYNTHEA, "a04017034521c0ee6c1206c961e5119df27ec6b158828fe52da497694e3d1f1d"),
}


def run(name, source, responses, root, git_sha=None):
    chart, checksum = CHARTS[name]
    blobs = {file: (source / file).read_bytes() for file in ("private.json", "views.json")}
    if digest(blobs["private.json"]) != checksum:
        raise ValueError("wrong private history")
    payload = parse(blobs["views.json"])
    variants = {"control", "enriched", "altered"}
    if (set(payload) != {"schema", "views"} or payload["schema"] != "paired-views.v1"
            or set(payload["views"]) != variants):
        raise ValueError("wrong version or missing pair")
    for variant, view in payload["views"].items():
        if view.get("as_of") != chart["cutoff"]:
            raise ValueError(f"{variant}: wrong cutoff")
        expected = expected_records(chart, variant)
        if view != {"patient": chart["patient"], "source": "clinic", "as_of": chart["cutoff"],
                    "records": expected}:
            raise ValueError(f"{variant}: unexpected patient, source or evidence")
    return capture(blobs, reference(chart), responses, root, git_sha, "paired")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("chart", choices=CHARTS)
    parser.add_argument("source", type=Path)
    parser.add_argument("responses", type=Path)
    parser.add_argument("root", type=Path)
    parser.add_argument("--git-sha")
    args = parser.parse_args(argv)
    result = run(args.chart, args.source, args.responses, args.root, args.git_sha)
    print(f"{result['passed']}/{result['total']} fixed responses passed")
    if result["passed"] != result["total"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
