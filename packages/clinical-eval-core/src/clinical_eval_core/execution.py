"""Validate which service owns a comparison run before creating artifacts."""

from __future__ import annotations

from .models import Backend, ComparisonSet
from .transports import _validate_chartsearchai_contract, get_transport_spec


def validate_execution_contract(
    comparison: ComparisonSet, backends: list[Backend]
) -> None:
    spec = get_transport_spec(comparison.transport)
    if spec is not None and spec.validate_contract is not None:
        spec.validate_contract(comparison, backends)
        return
    _validate_chartsearchai_contract(comparison, backends)
