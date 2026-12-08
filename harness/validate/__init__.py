"""Configure `clinical_eval_core` defaults and transport registrations for `harness.validate`."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from clinical_eval_core.config import configure_defaults
from clinical_eval_core.transports import (
    TransportSpec,
    _validate_chartsearchai_contract,
    _validate_hub_or_openai_contract,
    register_transport,
)

_SAFE_FAMILY_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _on_run_started(*, run_dir: Path | str | None = None, output_dir: Path | str | None = None) -> Any:
    from .live_dashboard import ensure_live_dashboard

    return ensure_live_dashboard(run_dir=run_dir, output_dir=output_dir)


def _write_dashboard_hook(run_dir: Path | str) -> Any:
    from .dashboard_data import write_dashboard_data

    return write_dashboard_data(run_dir)


def _load_family_categories(family: str) -> dict[str, str]:
    clean_family = str(family or "").strip().lower()
    if not clean_family or clean_family in {".", ".."} or not _SAFE_FAMILY_RE.fullmatch(clean_family):
        return {}
    cfg_path = _REPO_ROOT / "configs" / clean_family / "profiles.yaml"
    if not cfg_path.is_file():
        return {}
    try:
        import yaml

        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    raw_map = loaded.get("scenario_categories") if isinstance(loaded, dict) else None
    if not isinstance(raw_map, dict):
        return {}
    return {
        str(k).strip().lower(): str(v).strip()
        for k, v in raw_map.items()
        if str(k).strip() and str(v).strip()
    }


def _chartsearchai_factory(*args: Any, **kwargs: Any) -> Any:
    from . import client as client_mod

    return client_mod.ChartSearchAiClient(*args, **kwargs)


def _med_agent_hub_factory(*args: Any, **kwargs: Any) -> Any:
    from . import client as client_mod

    return client_mod.MedAgentHubClient(*args, **kwargs)


configure_defaults(
    project_name="clinical-ai-validation-harness",
    schema_prefix="openclinai",
    default_chart_base="https://openmrs.openclinai.org/openmrs/spa/patient",
    on_run_started=_on_run_started,
    write_dashboard_hook=_write_dashboard_hook,
    family_categories_loader=_load_family_categories,
    extra_arm_summary_keys=("catalyst",),
    extra_run_summary_fields={"catalyst": ("kind", "gate", "totals", "outcomes")},
)

register_transport(
    TransportSpec(
        name="chartsearchai",
        factory=_chartsearchai_factory,
        validate_contract=_validate_chartsearchai_contract,
    )
)
register_transport(
    TransportSpec(
        name="med-agent-hub",
        factory=_med_agent_hub_factory,
        validate_contract=_validate_hub_or_openai_contract,
    )
)
