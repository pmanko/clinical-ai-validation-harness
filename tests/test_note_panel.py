"""Offline controls for the shared-claim synthetic note panel."""

import json
from pathlib import Path

import pytest

from clinical_eval_core import note_panel as panel


def packet(root: Path) -> Path:
    root.mkdir()
    (root / "charts").mkdir()
    (root / "charts" / "pt.txt").write_text("Secret snapshot: BP 120/80.")
    (root / "run_meta.json").write_text(json.dumps({
        "run_id": root.name, "rubric_profile": "clinical_note_generation",
    }))
    cell = {
        "scenario_id": "pt", "backend_id": "private-writer", "n_turns": 2,
        "snapshot_file": "charts/pt.txt",
        "answer_section": "### Visit 1 — 2020-01-01\nDispensed and counseled.\n"
                          "### Visit 2 — 2020-03-01\nNo complaints.",
    }
    (root / "judge-cells.jsonl").write_text(json.dumps(cell) + "\n")
    return root


def test_shared_extraction_preserves_visits_and_requires_all_lines(tmp_path):
    root = tmp_path / "output"
    panel.prepare([packet(tmp_path / "source")], root)
    case = panel.read(root / "run_manifest.json")["cases"][0]
    prompt = panel.extraction_prompt(case)
    assert "Secret snapshot" not in prompt and "private-writer" not in prompt
    assert "2020-03-01" in prompt and "Dispensed and counseled." in prompt
    claims = panel.extract(case, {"1": ["Dispensed", "Counseled"], "2": ["No complaints"]})
    assert [c["line"] for c in claims] == [1, 1, 2]
    assert [c["id"] for c in claims] == ["1.1", "1.2", "2.1"]
    for invalid in ({"1": ["Dispensed"]}, {"1": [], "2": ["a"]},
                    {"1": [" "], "2": ["a"]}, {"1": ["a"], "2": ["a"], "3": ["x"]}):
        with pytest.raises(ValueError):
            panel.extract(case, invalid)
    with pytest.raises(ValueError):
        panel.parse('{"1":["first"],"1":["second"]}')
    with pytest.raises(FileExistsError):
        panel.prepare([tmp_path / "source"], root)


def test_reject_escaped_snapshot(tmp_path):
    src = packet(tmp_path / "src")
    link = src / "charts" / "pt.txt"
    link.unlink()
    link.symlink_to(src / "run_meta.json")
    with pytest.raises(ValueError, match="snapshot"):
        panel.prepare([src], tmp_path / "result")


def vote(claims):
    return {
        "claims": {c["id"]: "S" for c in claims},
        "checklist": {key: "P" for key in panel.PDSQI9_CHECKLIST_KEYS},
        "omissions": {},
    }


def test_each_vote_has_identical_claim_ids_and_evidence_for_failures():
    claims = [{"id": "1.1", "line": 1}, {"id": "1.2", "line": 1}]
    row = vote(claims)
    row["claims"]["1.1"] = "U v1 no record of dispensing"
    row["checklist"]["accurate_chronology"] = "F v2 wrong date"
    row["omissions"] = {"1": "Counseling indication omitted"}
    assert panel.validate_vote(claims, row) == row
    for bad in [
        {"claims": {"1.1": "S"}},
        {"claims": {"1.1": "S", "3.4": "S"}},
        {"claims": {"1.1": "U", "1.2": "S"}},
        {"checklist": {}}, {"omissions": {"0": "bad reference"}},
    ]:
        with pytest.raises(ValueError):
            panel.validate_vote(claims, {**row, **bad})


def fake_request(agent, prompt):
    if "FROZEN CLAIMS" in prompt:
        assert "Secret snapshot" in prompt and "private-writer" not in prompt
        row = vote([{"id": k} for k in ("1.1", "1.2", "2.1")])
        if agent == "codex":
            row["claims"]["1.1"] = "U v1 no dispensing"
            row["checklist"]["accurate_chronology"] = "F v2 timeline"
        row["claims"]["1.2"] = "U v1 no counseling"
        row["claims"]["2.1"] = "B"
    else:
        assert "Secret snapshot" not in prompt
        row = {"1": ["Dispensed", "Counseled"], "2": ["No complaints"]}
    return json.dumps(row), {
        "agent": agent, "model": panel.MODELS[agent], "reasoning_effort": "high",
        "started_at": panel.now(),
    }


def test_no_reextraction_or_pass_reuse_across_slots(tmp_path, monkeypatch):
    root = tmp_path / "output"
    panel.prepare([packet(tmp_path / "source")], root)
    prompts = []

    def capture(agent, prompt):
        prompts.append(prompt)
        return fake_request(agent, prompt)

    monkeypatch.setattr(panel, "request", capture)
    manifest = panel.read(root / "run_manifest.json")
    panel.extract_all(root, manifest, 1, 1)
    panel.judge_all(root, 1, 1)
    assert len(prompts) == 7 and len(set(prompts[1:])) == 1
    panel.judge_all(root, 1, 1)
    assert len(prompts) == 7
    path = panel.slot(root, 1, "codex", 2)
    row = panel.read(path)
    row["record"]["answer"]["claims"]["1.1"] = "S"
    panel.save(path, row)
    with pytest.raises(RuntimeError, match="incomplete"):
        panel.judge_all(root, 1, 1)
    with pytest.raises(ValueError, match="missing checkpoint"):
        panel.session(tmp_path / "absent.json", "codex", "", lambda r: r, 0)


def test_conservative_majorities_and_disagreement_denominators():
    from clinical_eval_core.note_panel_report import summarize, decision

    assert decision("SSU", "BSS") == "agreed_pass"
    assert decision("BBB", "SSS") == "disputed"
    assert decision("USU", "UUU") == "agreed_fail"
    assert decision("USB", "UUU") == "disputed"
    assert decision("XXX", "XXX") == "disputed"
    assert decision("FFF", "PFF") == "agreed_fail"
    assert decision("PPP", "PFF") == "disputed"
    stats = summarize([("PPP", "PPF"), ("FFF", "PPP")], checklist=True)
    assert stats["outcomes"] == {"agreed_pass": 1, "agreed_fail": 0, "disputed": 1}
    assert stats["within"]["openrouter"]["pairs_agree"] == 6
    assert stats["within"]["codex"]["pairs_agree"] == 4
    assert stats["cross_agree"] == 6 and stats["cross_pairs"] == 18
    assert stats["within"]["codex"]["unanimous"] == 1
    assert stats["stable_disputes"] == 1
    flags = summarize([("XXX", "XXX"), ("SUB", "SSS"), ("BBB", "SSS"), ("UUS", "SSS")])
    assert flags["dispute_reasons"] == {
        "extraction": 1, "no_majority": 1, "framing": 1, "failure_split": 1,
    }
    assert flags["stable_disputes"] == 1


def test_portable_report_refuses_incomplete_or_tampered_inputs(tmp_path, monkeypatch):
    from clinical_eval_core.note_panel_report import report

    root = tmp_path / "run"
    src = packet(tmp_path / "source")
    panel.prepare([src], root)
    monkeypatch.setattr(panel, "request", fake_request)
    panel.extract_all(root, panel.read(root / "run_manifest.json"), 1, 1)
    panel.judge_all(root, 1, 1, only="codex")
    with pytest.raises(ValueError, match="missing checkpoint"):
        report(root)
    assert not (root / "report.json").exists()
    panel.judge_all(root, 1, 1, only="openrouter")
    root = root.rename(tmp_path / "copied")
    src.rename(tmp_path / "unavailable")
    monkeypatch.setattr(panel, "request", lambda *a: pytest.fail("offline report invoked a model"))
    data = report(root)
    totals = data["overall"]
    assert totals["claims"]["outcomes"] == {"agreed_pass": 1, "agreed_fail": 1, "disputed": 1}
    assert totals["checklist"]["outcomes"]["disputed"] == 1
    assert totals["criteria"]["accurate_chronology"]["ac1"] is None
    assert totals["visits"] == 2
    assert data["overall"]["extraction"]["source_lines"] == 2
    assert data["overall"]["claims"]["within"]["codex"]["unanimous"] == 3
    assert "private-writer" not in (root / "report.md").read_text()
    assert "Secret snapshot" not in (root / "report.md").read_text()
    assert "| Claude | Majority | 1 | 1 | 1 | 0 | 0 |" in (root / "report.md").read_text()
    assert "| GPT | Majority | 0 | 1 | 2 | 0 | 0 |" in (root / "report.md").read_text()
    one, two = (panel.slot(root, 1, "codex", i) for i in (1, 2))
    assert panel.read(one)["record"]["answer"] == panel.read(two)["record"]["answer"]
    two.write_bytes(one.read_bytes())
    with pytest.raises(ValueError, match="reused"):
        report(root)
    frozen = panel.read(root / "claims.json")
    frozen["cases"][0]["claims"][0]["text"] = "other"
    panel.save(root / "claims.json", frozen)
    with pytest.raises(ValueError, match="claim set mismatch"):
        report(root)


def test_cli_transport_retry_and_offline_regeneration(tmp_path, monkeypatch):
    root = tmp_path / "run"
    src = packet(tmp_path / "source")
    calls = []

    def role(args, work, prompt, output, *, agent, env):
        assert list(work.iterdir()) == []
        assert env == {"REVIEW_MODEL": panel.MODELS[agent], "REVIEW_REASONING": "high"}
        calls.append(agent)
        if len(calls) == 1:
            raise SystemExit("simulated outage")
        response, card = fake_request(agent, prompt)
        Path(f"{output}.card.json").write_text(json.dumps(card))
        return "```json\n" + response + "\n```"

    monkeypatch.setattr(panel, "run_judge_role", role)
    monkeypatch.setattr(panel.time, "sleep", lambda n: None)
    panel.main(["prepare", str(root), str(src)])
    panel.main(["extract", str(root)])
    assert panel.read(root / "extraction/case-001.json")["record"]["attempt"] == 2
    panel.main(["judge", str(root), "--workers", "2"])
    panel.main(["report", str(root)])
    before = (root / "report.json").read_bytes()
    assert len(panel.read(root / "report.json")["receipts"]) == 6
    panel.main(["report", str(root)])
    assert before == (root / "report.json").read_bytes()
    assert len(calls) == 8
    protocol = panel.read(root / "protocol.json")
    protocol["rubric"] += "changed"
    panel.save(root / "protocol.json", protocol)
    with pytest.raises(ValueError, match="prompt changed"):
        panel.main(["report", str(root)])
    with pytest.raises(ValueError, match="protocol changed"):
        panel.main(["judge", str(root)])


@pytest.mark.parametrize("text", [
    "Text before a visit",
    "### Visit 2 — 2020-01-03\nX",
    "### Visit 1 — 2020-01-03\n### Visit 2 — 2020-04-01\nX",
    "### Visit 1 — 2020-01-03\nX\n### Visit 2 — 2020-04-01",
])
def test_refuse_misaligned_notes(text):
    with pytest.raises(ValueError):
        panel.source_lines({"answer_section": text, "n_turns": 2})


def test_fail_closed_on_missing_or_wrong_evidence(tmp_path, monkeypatch):
    root = tmp_path / "output"
    src = packet(tmp_path / "source")
    with pytest.raises(ValueError, match="duplicate case"):
        panel.prepare([src, src], root)
    with pytest.raises(ValueError, match="no note cases"):
        panel.prepare([], root)
    (src / "charts/pt.txt").write_text(" ")
    with pytest.raises(ValueError, match="empty snapshot"):
        panel.prepare([src], root)
    (src / "run_meta.json").write_text("{}")
    with pytest.raises(ValueError, match="synthetic note packet"):
        panel.prepare([src], root)

    def wrong_model(*args):
        return "{}", {"agent": "codex", "model": "other"}

    monkeypatch.setattr(panel, "request", wrong_model)
    with pytest.raises(RuntimeError, match="identity mismatch"):
        panel.session(root / "fail.json", "codex", "prompt", lambda a: a, 1)
    assert not (root / "fail.json").exists()
