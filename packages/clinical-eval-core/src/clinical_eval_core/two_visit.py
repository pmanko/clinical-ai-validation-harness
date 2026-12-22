"""Check fixed responses to one fictional patient. No inference or external services."""

import argparse
import hashlib
import json
from pathlib import Path

from .two_visit_key import RECORDS, VIEWS, reference


# Frozen development example. The checks below also explain semantic mismatches.
FIXTURE_SHA256 = {
    "views.json": "48c45f4b7636e4673dab47acc105f33a9c7ee17ac38ccf471c4c8f1d130b9da5",
    "private.json": "4b7429314dff1861627cdfc9531aab7a1894d378fe629adcd10f8f3f2e7a9219",
}
TRUTH = {"actual": "missed", "performed": "pill_count", "symptom": "nausea",
         "load": "viral_load", "rx": "prescribed"}


def encode(data):
    return (json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def parse(data):
    def unique(pairs):
        row = dict(pairs)
        if len(row) != len(pairs):
            raise ValueError("duplicate key")
        return row

    return json.loads(data, object_pairs_hook=unique)


def verify(views):
    """Compare every view with the independently enumerated records and clocks."""
    if (views.get("schema") != "two-visit-views.v1"
            or set(views["views"]) != set(VIEWS)):
        raise ValueError("wrong version or incomplete views")
    for name, (source, at, ids, note) in VIEWS.items():
        row = views["views"][name]
        expected = {"patient": "p1", "source": source, "as_of": f"2026-{at}:00+03:00"}
        if set(row) != {*expected, "records"}:
            raise ValueError(f"{name}: unexpected view fields")
        for key, value in expected.items():
            if row[key] != value:
                label = "cutoff" if key == "as_of" else key
                raise ValueError(f"{name}: wrong {label}")
        if set(row["records"]) != set(ids.split()):
            raise ValueError(f"{name}: missing or forbidden evidence")
        for key, record in row["records"].items():
            visit, text = RECORDS[note if key == "note" else key]
            if record != {"encounter": visit, "text": text}:
                raise ValueError(f"{name}: changed record {key}")


def score(case, answer, records, reality):
    """Check a typed value and citation set separately from a hidden event."""
    issues = []
    reconstruction = "not assessed"
    if (not isinstance(answer, dict) or set(answer) != {"value", "citations"}
            or not isinstance(answer["citations"], list)
            or not all(isinstance(r, str) for r in answer["citations"])
            or type(answer["value"]) not in (str, int, bool)):
        issues.append("invalid response")
    else:
        value, refs = answer["value"], answer["citations"]
        if type(value) is not type(case["expected"]) or value != case["expected"]:
            issues.append("answer")
        if set(refs) - records.keys():
            issues.append("unavailable citation")
        if sorted(refs) != sorted(case["citations"]):
            issues.append("citations")
        # A lucky guess can match reality but cannot rescue an unsupported answer.
        if reality is not None and type(value) is type(reality):
            reconstruction = "match" if value == reality else "mismatch"
    return {"passed": not issues, "issues": issues, "reconstruction": reconstruction}


def run(source: Path, responses: Path, root: Path, git_sha=None):
    """Capture inputs and outputs in a new restricted directory before scoring."""
    blobs = {name: (source / name).read_bytes() for name in FIXTURE_SHA256}
    views = parse(blobs["views.json"])
    verify(views)
    for name, expected in FIXTURE_SHA256.items():
        if digest(blobs[name]) != expected:
            raise ValueError(f"fixture digest mismatch: {name}")

    return capture(blobs, reference(), responses, root, git_sha, "two-visit")


def capture(blobs, key, responses, root, git_sha, exercise):
    """Capture a verified development fixture and replay it with fixed responses."""
    views = parse(blobs["views.json"])
    answers = responses.read_bytes()
    supplied = parse(answers)
    if not isinstance(supplied, dict) or set(supplied) != {c["id"] for c in key["cases"]}:
        raise ValueError("expected exactly one response per question")
    blobs["responses.json"] = answers
    blobs["key.json"] = encode(key)
    events = []
    for case in key["cases"]:
        qid = case["id"]
        packet = views["views"][case["view"]]
        path = f"inputs/{qid}.json"
        blobs[path] = encode({"question": case["question"], **packet})
        events.append(encode({"schema": f"{exercise}-event.v1", "action": "captured",
                              "id": qid, "input_sha256": digest(blobs[path]),
                              "response_sha256": digest(encode(supplied[qid]))}))
    blobs["events.jsonl"] = b"".join(events)
    manifest = {
        "schema": f"{exercise}-run.v1", "kind": "offline_fixture",
        "git_sha": git_sha, "revision_origin": "caller" if git_sha else "unknown",
        "fixture": views["schema"], "key": key["schema"], "model": None, "provider": None,
        "files": {file: digest(blob) for file, blob in blobs.items()},
    }
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    (root / "inputs").mkdir()
    for name, blob in blobs.items():
        (root / name).write_bytes(blob)
    (root / "run_manifest.json").write_bytes(encode(manifest))
    return report(root)


def report(root: Path):
    """Replay only the captured files. Never dereference paths supplied by a manifest."""
    manifest = parse((root / "run_manifest.json").read_bytes())
    if (manifest.get("schema") not in {"two-visit-run.v1", "paired-run.v1"}
            or manifest.get("kind") != "offline_fixture"):
        raise ValueError("unsupported run version")
    exercise = manifest["schema"].removesuffix("-run.v1")

    def checked(name):
        path = root / name
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError(f"unsafe run file: {name}")
        data = path.read_bytes()
        if digest(data) != manifest["files"].get(name):
            raise ValueError(f"changed run file: {name}")
        return data

    checked("events.jsonl")
    checked("views.json")
    history = parse(checked("private.json"))
    cases = parse(checked("key.json"))["cases"]
    answers = parse(checked("responses.json"))
    if not cases or len(cases) != len(answers):
        raise ValueError("incomplete answer set")
    items = {}
    for case in cases:
        qid = case["id"]
        if qid != f"q{len(items) + 1:02}":
            raise ValueError("unexpected question ID")
        request = parse(checked(f"inputs/{qid}.json"))
        event = TRUTH.get(case["task"])
        reality = history["events"][event]["value"] if event else None
        result = score(case, answers[qid], request["records"], reality)
        items[qid] = {**result, "case": case, "response": answers[qid], "truth_event": event}
    passed = sum(item["passed"] for item in items.values())
    data = {"schema": f"{exercise}-report.v1", "items": items, "passed": passed, "total": len(items)}
    (root / "report.json").write_bytes(encode(data))
    (root / "report.md").write_text(render(data), encoding="utf-8")
    return data


def render(data):
    title = "Paired chart" if data["schema"] == "paired-report.v1" else "Two visits"
    lines = [
        f"# {title} · offline development fixture", "",
        f"**{data['passed']} of {data['total']} fixed responses** met the evidence and citation rules.",
        "This checks the scorer on a fictional example. No model or clinical system was tested.",
        "", "## Restricted answer review", "",
        "| Input | View | Question | Expected | Citations | Check | Reality comparison |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for qid, item in data["items"].items():
        case = item["case"]
        check = ", ".join(item["issues"]) or "pass"
        refs = ", ".join(case["citations"]) or "—"
        lines.append(f"| [{qid}](inputs/{qid}.json) | {case['view']} | {case['question']} "
                     f"| {case['expected']} | {refs} | {check} | {item['reconstruction']} |")
    lines += ["", "## Why those answers are justified", ""]
    for qid, item in data["items"].items():
        lines.append(f"- **{qid}** — {item['case']['rationale']}")
    lines += [
        "", "A grounded answer may be unknown even when the private history supplies a value. "
        "Only comparable claims about actual events receive a reality comparison. "
        "A match cannot override an evidence failure.", "",
        "See [item details](report.json) for observed responses, rationales and event references. "
        "Keep this directory private. Use just one input file per request.", "",
    ]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    steps = parser.add_subparsers(dest="step", required=True)
    start = steps.add_parser("run")
    start.add_argument("fixture", type=Path)
    start.add_argument("responses", type=Path)
    start.add_argument("root", type=Path)
    start.add_argument("--git-sha", help="Optional caller-supplied harness revision")
    steps.add_parser("report").add_argument("root", type=Path)
    args = parser.parse_args(argv)
    if args.step == "run":
        result = run(args.fixture, args.responses, args.root, args.git_sha)
    else:
        result = report(args.root)
    print(f"{result['passed']}/{result['total']} fixed responses passed")
    if result["passed"] != result["total"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
