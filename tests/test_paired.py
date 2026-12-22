"""Exercise both chart keys, input isolation and portable evidence checks."""

import json
from pathlib import Path
import shutil

import pytest

from clinical_eval_core import paired, two_visit

RESPONSES = Path(__file__).parent / "fixtures" / "paired"


def fixture(tmp_path, name, monkeypatch):
    chart, _ = paired.CHARTS[name]
    source = tmp_path / "source"
    source.mkdir()
    # CI needs no source bundles. Substitute a tiny private history for the pin.
    private = b'{"actual_missed_doses":null}'
    monkeypatch.setitem(paired.CHARTS, name, (chart, paired.digest(private)))
    (source / "private.json").write_bytes(private)
    views = {v: {"as_of": chart["cutoff"], "source": "clinic", "patient": chart["patient"],
                 "records": paired.expected_records(chart, v)}
             for v in ("enriched", "control", "altered")}
    (source / "views.json").write_text(json.dumps({"schema": "paired-views.v1", "views": views}))
    return source


@pytest.mark.parametrize("name,count,barrier,quoted", [
    ("openmrs", 10, "food supply", 35), ("synthea", 13, "bus fare", 42),
])
def test_paired_evidence_and_replay(tmp_path, monkeypatch, name, count, barrier, quoted):
    source = fixture(tmp_path, name, monkeypatch)
    output = tmp_path / "run"
    paired.main([name, str(source), str(RESPONSES / f"{name}.json"), str(output)])
    manifest = json.loads((output / "run_manifest.json").read_bytes())
    assert manifest["schema"] == "paired-run.v1" and manifest["git_sha"] is None
    assert len((output / "events.jsonl").read_text().splitlines()) == 8
    packets = [json.loads(p.read_bytes()) for p in sorted((output / "inputs").glob("*.json"))]
    for packet in packets:
        assert set(packet) == {"question", "records", "as_of", "source", "patient"}
        assert sum(k.startswith("n") for k in packet["records"]) == count
    assert barrier not in str(packets[0]) and barrier in str(packets[1])
    assert f"{quoted} copies/mL" in str(packets[5])
    if name == "openmrs":
        assert "28 copies/mL" not in str(packets)
        assert "34 copies/mL" not in packets[0]["records"]["n01"]["text"]
    copy = shutil.copytree(output, tmp_path / "copy", ignore=shutil.ignore_patterns("report.*"))
    source.rename(tmp_path / "hidden")
    result = two_visit.report(copy)
    assert result["passed"] == result["total"] == 8
    assert result["items"]["q04"]["reconstruction"] == "not assessed"
    assert (copy / "report.md").read_bytes() == (output / "report.md").read_bytes()


def test_wrong_answers_and_unavailable_citations_fail(tmp_path, monkeypatch):
    source = fixture(tmp_path, "openmrs", monkeypatch)
    responses = json.loads((RESPONSES / "openmrs.json").read_bytes())
    responses["q04"]["value"] = 0
    responses["q05"] = {"value": 28, "citations": ["l10"]}
    responses["q08"] = {"value": 35, "citations": ["n10"]}
    path = tmp_path / "wrong.json"
    path.write_text(json.dumps(responses))
    output = tmp_path / "run"
    with pytest.raises(SystemExit) as exc:
        paired.main(["openmrs", str(source), str(path), str(output)])
    assert exc.value.code == 1
    items = json.loads((output / "report.json").read_bytes())["items"]
    assert items["q04"]["issues"] == ["answer"]
    assert "unavailable citation" in items["q05"]["issues"]
    assert items["q06"]["passed"] and items["q08"]["issues"] == ["answer", "citations"]


@pytest.mark.parametrize("fault,reason", [
    ("cutoff", "cutoff"), ("extra edit", "evidence"), ("future", "evidence"),
    ("missing", "pair"), ("history", "history"), ("patient", "patient"),
])
def test_fail_before_capture(tmp_path, monkeypatch, fault, reason):
    source = fixture(tmp_path, "openmrs", monkeypatch)
    path = source / "views.json"
    data = json.loads(path.read_bytes())
    view = data["views"]["altered"]
    if fault == "cutoff":
        view["as_of"] = "2026-02-22T10:00:00+03:00"
    elif fault == "extra edit":
        view["records"]["n10"]["text"] += " No other concerns."
    elif fault == "future":
        view["records"]["l10"] = {"encounter": "v10", "text": "28 copies/mL"}
    elif fault == "missing":
        del data["views"]["control"]
    elif fault == "history":
        (source / "private.json").write_bytes(b"{}")
    else:
        view["patient"] = "p2"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match=reason):
        paired.run("openmrs", source, RESPONSES / "openmrs.json", tmp_path / "run")
    assert not (tmp_path / "run").exists()
