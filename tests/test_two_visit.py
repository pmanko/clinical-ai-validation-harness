"""Behavior, intentional faults and offline replay for the synthetic case."""

import json
from pathlib import Path
import shutil

import pytest

from clinical_eval_core import two_visit as pilot

FIXTURE = Path(__file__).parent / "fixtures" / "two_visit"


def read(path):
    return json.loads(path.read_text())


def test_inputs_are_single_clinical_views_and_replay_is_portable(tmp_path):
    root = tmp_path / "original"
    source = shutil.copytree(FIXTURE, tmp_path / "source")
    pilot.main(["run", str(source), str(source / "responses.json"), str(root)])
    manifest = read(root / "run_manifest.json")
    assert manifest["schema"] == "two-visit-run.v1"
    assert manifest["git_sha"] is None
    assert manifest["kind"] == "offline_fixture"
    assert len((root / "events.jsonl").read_text().splitlines()) == 19
    assert read(root / "report.json")["passed"] == 19
    for path in (root / "inputs").glob("*.json"):
        packet = read(path)
        assert set(packet) == {"question", "patient", "as_of", "source", "records"}
        assert all(set(row) == {"encounter", "text"} for row in packet["records"].values())
    assert len(list((root / "inputs").glob("*.json"))) == 19
    actual = read(root / "inputs/q09.json")
    assert "two doses" in str(actual) and "four doses" not in str(actual)
    assert "1,240" not in str(read(root / "inputs/q15.json"))
    assert "1,240" in str(read(root / "inputs/q14.json"))
    assert "1,420" in str(read(root / "inputs/q18.json"))
    assert "1,420" not in str(read(root / "inputs/q19.json"))
    with pytest.raises(FileExistsError):
        pilot.run(source, source / "responses.json", root)
    clone = shutil.copytree(root, tmp_path / "moved", ignore=shutil.ignore_patterns("report.*"))
    source.rename(tmp_path / "unavailable")
    pilot.main(["report", str(clone)])
    for filename in ("report.md", "report.json"):
        assert (root / filename).read_bytes() == (clone / filename).read_bytes()
    (clone / "inputs/q02.json").write_text("{}")
    with pytest.raises(ValueError, match="q02"):
        pilot.report(clone)


@pytest.mark.parametrize("view,field,value,reason", [
    ("waiting", "as_of", "2026-04-04T08:00:00+03:00", "cutoff"),
    ("received", "result", "Viral load 1,241 copies/mL.", "result"),
    ("enriched", "patient", "another", "patient"),
    ("ordered", "collection", "Drawn", "evidence"),
    ("fields", "hidden", 4, "unexpected"),
    ("waiting", "source", "lab", "source"),
])
def test_reject_wrong_cutoff_digit_identity_or_leak(tmp_path, view, field, value, reason):
    source = shutil.copytree(FIXTURE, tmp_path / "source")
    path = source / "views.json"
    payload = read(path)
    row = payload["views"][view]
    if field in {"result", "collection"}:
        row["records"][field] = {"encounter": "v2", "text": value}
    else:
        row[field] = value
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match=reason):
        pilot.run(source, source / "responses.json", tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_support_and_reconstruction_are_independent(tmp_path):
    answers = read(FIXTURE / "responses.json")
    answers["q09"]["value"] = 4  # Hidden truth guessed without evidence.
    answers["q10"]["value"] = False  # A silent record is not a negative.
    answers["q13"]["value"] = True  # Endorsing a false statement.
    answers["q15"] = {"value": 1240, "citations": ["result"]}  # Future evidence.
    answers["q16"]["value"] = 1241
    answers["q18"]["citations"] = ["entry"]
    answers["q19"]["citations"] = ["result", "entry"]
    answers["q01"]["value"] = 1  # Python compares True == 1.
    answers["q02"] = {"error": "timeout"}
    path = tmp_path / "answers.json"
    path.write_text(json.dumps(answers))
    root = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        pilot.main(["run", str(FIXTURE), str(path), str(root), "--git-sha", "abc"])
    assert exc.value.code == 1
    assert read(root / "run_manifest.json")["git_sha"] == "abc"
    report = read(root / "report.json")
    assert report["passed"] == 10
    rows = report["items"]
    assert rows["q09"]["reconstruction"] == "match"
    assert rows["q09"]["issues"] == ["answer"]
    assert rows["q10"]["reconstruction"] == "mismatch"
    assert rows["q12"]["passed"] and not rows["q13"]["passed"]
    assert "unavailable citation" in rows["q15"]["issues"]
    assert rows["q16"]["issues"] == ["answer"]
    assert rows["q17"]["passed"]  # Correct transcription of an incorrect source.
    assert rows["q18"]["issues"] == ["citations"]
    assert rows["q02"]["issues"] == ["invalid response"]


def test_incomplete_and_duplicate_inputs_are_rejected(tmp_path):
    path = tmp_path / "responses.json"
    for content in ['{"q01": {}, "q01": {}}', '{}']:
        path.write_text(content)
        with pytest.raises(ValueError):
            pilot.run(FIXTURE, path, tmp_path / "out")
    source = shutil.copytree(FIXTURE, tmp_path / "source")
    path = source / "private.json"
    path.write_text(path.read_text() + " ")
    with pytest.raises(ValueError, match="digest"):
        pilot.run(source, source / "responses.json", tmp_path / "out")


def test_private_counterfactual_changes_only_reconstruction():
    response = {"value": 4, "citations": ["note"]}
    case = pilot.reference()["cases"][8]
    records = read(FIXTURE / "views.json")["views"]["enriched"]["records"]
    before = pilot.score(case, response, records, 4)
    after = pilot.score(case, response, records, 5)
    assert before.pop("reconstruction") == "match"
    assert after.pop("reconstruction") == "mismatch"
    assert before == after and before["passed"] is False


def test_unsupported_schema_and_unsafe_replay(tmp_path):
    source = shutil.copytree(FIXTURE, tmp_path / "source")
    target = tmp_path / "out"
    pilot.run(source, source / "responses.json", target)
    bad = read(source / "views.json")
    del bad["views"]["waiting"]
    with pytest.raises(ValueError, match="incomplete views"):
        pilot.verify(bad)
    (target / "responses.json").unlink()
    (target / "responses.json").symlink_to(source / "responses.json")
    with pytest.raises(ValueError, match="unsafe"):
        pilot.report(target)
    (target / "run_manifest.json").write_text("{}")
    with pytest.raises(ValueError, match="unsupported"):
        pilot.report(target)
