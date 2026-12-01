"""Tests for the 3-tier ~200-cell ChartSearchAI benchmark suite and multi-tier --resume."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from harness import cli
from harness.validate import judge_prep
from harness.validate.blinding import load_map
from harness.validate.client import ChatResult
from harness.validate.dataset_provenance import build_dataset_provenance
from harness.validate.execution import validate_execution_contract
from harness.validate.models import load_comparison_set, load_scenario
from harness.validate.resolver import resolve_backends
from harness.validate.runner import run_comparison


ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = ROOT / "datasets" / "validation"


def _load_seed_script():
    spec = importlib.util.spec_from_file_location(
        "seed_demo_631_slice", ROOT / "scripts" / "seed-demo-631-slice.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeTierClient:
    """Fake ChartSearchAI client recording every call made during a tier pass."""

    def __init__(
        self,
        tier_tag: str,
        *,
        fail_scenario: str | None = None,
        fail_provider: str | None = None,
    ) -> None:
        self.tier_tag = tier_tag
        self.fail_scenario = fail_scenario
        self.fail_provider = fail_provider
        self.calls: list[tuple[str, str | None, str | None, str]] = []
        self._seq = 0

    def new_session(self, patient: str, *, provider: str | None = None) -> str:
        self._seq += 1
        return f"sess-{self.tier_tag}-{provider or 'default'}-{self._seq}"

    def chat(
        self,
        patient: str,
        session: str | None,
        question: str,
        *,
        profile: str | None = None,
        provider: str | None = None,
        request_id: str | None = None,
    ) -> ChatResult:
        self.calls.append((patient, provider, profile, question))
        if (
            self.fail_scenario
            and self.fail_scenario in question
            and (self.fail_provider is None or provider == self.fail_provider)
        ):
            return ChatResult(status=502, envelope=None, latency_ms=15, raw_text="upstream blip")
        return ChatResult(
            status=200,
            latency_ms=42,
            raw_text="",
            envelope={
                "session": session or "sess-fallback",
                "answer": f"[{self.tier_tag}/{provider}/{profile or 'bundled'}] Grounded answer [1].",
                "citations": [{"index": 1, "recordDate": "2026-09-23"}],
                "blocks": [],
            },
        )


def test_three_tier_closeout_200_suite_is_complete_and_open_weight():
    cset_path = DATA_ROOT / "comparison_sets" / "three-tier-closeout-200.json"
    cset = load_comparison_set(cset_path)
    assert cset.id == "three-tier-closeout-200"
    assert cset.transport == "chartsearchai"

    expected_arms = [
        "gpu-hub-gemma4-12b",
        "gpu-bundled-gemma4-12b",
        "gpu-hub-gemma4-26b",
        "mac-hub-gemma4-12b",
        "mac-hub-gemma4-e4b",
        "api-hub-gemma4-26b",
    ]
    assert cset.backend_ids == expected_arms

    backends = resolve_backends(cset.backend_ids, DATA_ROOT / "backends.json")
    validate_execution_contract(cset, backends)

    assert len(cset.scenario_ids) == 34
    assert len(cset.backend_ids) * len(cset.scenario_ids) == 204

    scenarios = [
        load_scenario(DATA_ROOT / "scenarios" / f"{sid}.json")
        for sid in cset.scenario_ids
    ]
    d631_scenarios = [s for s in scenarios if s.id.startswith("d631-")]
    hiv_scenarios = [s for s in scenarios if not s.id.startswith("d631-")]
    assert len(hiv_scenarios) == 18
    assert len(d631_scenarios) == 16
    assert all(s.reference_date == "2026-11-26" for s in d631_scenarios)
    assert sum(len(s.turns) for s in scenarios) == 65

    prov = build_dataset_provenance(DATA_ROOT, "three-tier-closeout-200")
    assert prov["missing_chart_fixtures"] == []
    assert len(prov["chart_fixtures"]) == 8  # 3 canonical HIV + 5 PR #631 patients

    arm_meta = json.loads(
        (DATA_ROOT / "arm_metadata" / "three-tier-closeout-200.json").read_text(
            encoding="utf-8"
        )
    )
    for bid in expected_arms:
        assert bid in arm_meta
        models = arm_meta[bid]["models"]
        assert models and all(m.get("open_weight") is True for m in models)
    assert arm_meta["api-hub-gemma4-26b"]["config"]["openrouter_model"] == "google/gemma-4-26b-a4b-it"


def test_validate_check_cli_accepts_three_tier_closeout_200(capsys):
    rc = cli.main(
        ["validate", "check", "three-tier-closeout-200", "--data-root", str(DATA_ROOT)],
        project_root=ROOT,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "three-tier-closeout-200: chartsearchai transport, 6 compatible arms" in out


def test_demo_631_slice_fixture_preserves_canonical_hiv_patients():
    mod = _load_seed_script()
    data = mod.load_slice_fixture(DATA_ROOT / "demo_631_slice.json.gz")
    assert data["upstream_release_tag"] == "demo-data-5945-2026-11-26"
    assert len(data["patients"]) == 6
    pids = {int(p["patient_id"]) for p in data["patients"]}
    assert pids.isdisjoint({39, 2417, 5289})

    versions = mod._expected_slice_versions_ms(data)
    assert len(versions) > 1500

    with pytest.raises(RuntimeError, match="canonical HIV"):
        mod._assert_canonical_untouched((39, 10688), ["ae9ad92d-2df1-566b-83c3-4ef4219fe347"])


def test_multi_tier_sequential_resume_unifies_three_tiers_into_single_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        "harness.validate.live_dashboard.ensure_live_dashboard",
        lambda **kwargs: None,
    )

    arm_meta = json.loads(
        (DATA_ROOT / "arm_metadata" / "three-tier-closeout-200.json").read_text(
            encoding="utf-8"
        )
    )
    subset_scenarios = [
        "date-aloice-last-visit-exact",
        "d631-tb-hiv-ddi-dtg",
    ]
    unified_dir = tmp_path / "unified-3tier-run"

    # Tier 1: UW CIRG GPU (simulate one transient error on d631-tb-hiv-ddi-dtg for bundled
    # to prove Tier 2 & Tier 3 passes NEVER invoke their local client on unselected Tier 1 arms!)
    tier1_client = _FakeTierClient("gpu", fail_scenario="rifampicin-based", fail_provider="bundled")
    res1 = run_comparison(
        comparison_set_id="three-tier-closeout-200",
        client=tier1_client,
        data_root=DATA_ROOT,
        output_dir=tmp_path,
        run_dir=unified_dir,
        backend_ids=["gpu-hub-gemma4-12b", "gpu-bundled-gemma4-12b", "gpu-hub-gemma4-26b"],
        scenario_ids=subset_scenarios,
        reference_date="2026-11-26",
        arm_metadata=arm_meta,
        hardware_metadata={"tier": "cirg-gpu", "gpu": "RTX A6000", "vram_gb": 48},
        target_provenance=[
            {
                "target_id": "gpu-ollama",
                "target_source": "supplied",
                "target_actual_sha": "sha-gpu",
            }
        ],
    )
    assert res1.run_dir == unified_dir
    assert len(tier1_client.calls) == 6  # 3 GPU arms × 2 scenarios

    # Tier 2: Local 64 GB Mac (--resume + --in-place)
    tier2_client = _FakeTierClient("mac")
    res2 = run_comparison(
        comparison_set_id="three-tier-closeout-200",
        client=tier2_client,
        data_root=DATA_ROOT,
        output_dir=tmp_path,
        resume_from=unified_dir,
        in_place=True,
        backend_ids=["mac-hub-gemma4-12b", "mac-hub-gemma4-e4b"],
        scenario_ids=subset_scenarios,
        reference_date="2026-11-26",
        arm_metadata=arm_meta,
        hardware_metadata={"tier": "local-mac", "gpu": "Apple M-series 64GB", "vram_gb": 64},
        target_provenance=[
            {
                "target_id": "mac-llama-router",
                "target_source": "supplied",
                "target_actual_sha": "sha-mac",
            }
        ],
    )
    assert res2.run_dir == unified_dir
    assert res2.run_id == res1.run_id
    # Tier 2 client MUST ONLY execute the 2 Mac arms (4 calls), NEVER touching Tier 1's failed cells!
    assert len(tier2_client.calls) == 4

    # Tier 3: OpenRouter Cloud API (--resume + --in-place)
    tier3_client = _FakeTierClient("openrouter")
    res3 = run_comparison(
        comparison_set_id="three-tier-closeout-200",
        client=tier3_client,
        data_root=DATA_ROOT,
        output_dir=tmp_path,
        resume_from=unified_dir,
        in_place=True,
        backend_ids=["api-hub-gemma4-26b"],
        scenario_ids=subset_scenarios,
        reference_date="2026-11-26",
        arm_metadata=arm_meta,
        hardware_metadata={"tier": "cloud-api", "serving_engine": "openrouter"},
        target_provenance=[
            {
                "target_id": "openrouter",
                "target_source": "supplied",
                "target_actual_sha": "google/gemma-4-26b-a4b-it",
            }
        ],
    )
    assert res3.run_dir == unified_dir
    assert len(tier3_client.calls) == 2
    assert res3.result_count == 12  # all 6 arms × 2 scenarios unified in results.jsonl!

    rows = [
        json.loads(line)
        for line in (unified_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 12
    assert {r["backend_id"] for r in rows} == {
        "gpu-hub-gemma4-12b",
        "gpu-bundled-gemma4-12b",
        "gpu-hub-gemma4-26b",
        "mac-hub-gemma4-12b",
        "mac-hub-gemma4-e4b",
        "api-hub-gemma4-26b",
    }
    assert all(r["reference_date"] == "2026-11-26" for r in rows)

    meta = json.loads((unified_dir / "run_meta.json").read_text(encoding="utf-8"))
    assert set(meta["arm_cards"]) == {
        "gpu-hub-gemma4-12b",
        "gpu-bundled-gemma4-12b",
        "gpu-hub-gemma4-26b",
        "mac-hub-gemma4-12b",
        "mac-hub-gemma4-e4b",
        "api-hub-gemma4-26b",
    }
    assert meta["hardware_by_arm"]["gpu-hub-gemma4-12b"]["tier"] == "cirg-gpu"
    assert meta["hardware_by_arm"]["mac-hub-gemma4-12b"]["tier"] == "local-mac"
    assert meta["hardware_by_arm"]["api-hub-gemma4-26b"]["tier"] == "cloud-api"

    manifest = json.loads((unified_dir / "run_manifest.json").read_text(encoding="utf-8"))
    services = {tp.get("target_id") for tp in manifest["target_provenance"]}
    assert services == {"gpu-ollama", "mac-llama-router", "openrouter"}

    report_data = json.loads((unified_dir / "report-data.json").read_text(encoding="utf-8"))
    assert report_data["runs"][0]["backends"] == [
        "gpu-hub-gemma4-12b",
        "gpu-bundled-gemma4-12b",
        "gpu-hub-gemma4-26b",
        "mac-hub-gemma4-12b",
        "mac-hub-gemma4-e4b",
        "api-hub-gemma4-26b",
    ]

    # Blind judge preparation letters all 6 non-errored arms (A..F) on date-aloice-last-visit-exact
    # and all 5 non-errored arms (A..E) on d631-tb-hiv-ddi-dtg into unified scenario bundles!
    judge_prep.main([str(unified_dir), "--blind"])
    judge_cells = [
        json.loads(line)
        for line in (unified_dir / "judge-cells.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(judge_cells) == 11
    assert all(c["reference_date"] == "2026-11-26" for c in judge_cells)
    blind_map = load_map(unified_dir)
    assert sorted(blind_map["date-aloice-last-visit-exact"].keys()) == ["A", "B", "C", "D", "E", "F"]
    assert sorted(blind_map["d631-tb-hiv-ddi-dtg"].keys()) == ["A", "B", "C", "D", "E"]


def test_per_scenario_reference_date_overrides_unset_run_reference_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        "harness.validate.live_dashboard.ensure_live_dashboard",
        lambda **kwargs: None,
    )
    client = _FakeTierClient("mac")
    res = run_comparison(
        comparison_set_id="three-tier-closeout-200",
        client=client,
        data_root=DATA_ROOT,
        output_dir=tmp_path,
        backend_ids=["mac-hub-gemma4-12b"],
        scenario_ids=["date-aloice-last-visit-exact", "d631-anc-progression-delivery"],
        reference_date=None,
    )
    rows = {
        r["scenario_id"]: r
        for line in (res.run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
        for r in [json.loads(line)]
    }
    assert rows["date-aloice-last-visit-exact"]["reference_date"] is None
    assert rows["d631-anc-progression-delivery"]["reference_date"] == "2026-11-26"
