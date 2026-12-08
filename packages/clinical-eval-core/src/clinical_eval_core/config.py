"""Runtime defaults and extension hooks for `clinical-eval-core` consumers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


def discover_repo_root(anchor: Path) -> Path:
    """Locate the enclosing checkout root when running inside a source tree."""
    resolved = anchor.resolve()
    for parent in resolved.parents:
        if (parent / ".claude" / "skills" / "clinical-answer-scoring").is_dir():
            return parent
    parents = resolved.parents
    if len(parents) > 3 and parents[2].name == "src" and parents[3].name == "clinical-eval-core":
        return parents[3]
    return parents[2] if len(parents) > 2 else resolved.parent


@dataclass
class EvalCoreDefaults:
    """Mutable process-level configuration injected by downstream harnesses."""

    project_name: str = "clinical-eval-core"
    schema_prefix: str = "clinical_eval"
    default_chart_base: str | None = None
    on_run_started: Callable[..., Any] | None = None
    write_dashboard_hook: Callable[[Path], Any] | None = None
    family_categories_loader: Callable[[str], dict[str, str]] | None = None
    extra_arm_summary_keys: tuple[str, ...] = ()
    extra_run_summary_fields: dict[str, tuple[str, ...]] = field(default_factory=dict)


_DEFAULTS = EvalCoreDefaults()


def get_defaults() -> EvalCoreDefaults:
    """Return the active runtime defaults."""
    return _DEFAULTS


def configure_defaults(**overrides: Any) -> EvalCoreDefaults:
    """Update runtime defaults in place for the current process."""
    for key, value in overrides.items():
        if not hasattr(_DEFAULTS, key):
            raise AttributeError(f"Unknown EvalCoreDefaults field: {key!r}")
        setattr(_DEFAULTS, key, value)
    return _DEFAULTS
