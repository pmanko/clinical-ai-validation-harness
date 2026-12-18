"""Packaged resources for `clinical_eval_core` (rubrics and judge briefs)."""

from __future__ import annotations

from importlib import resources
import json
from pathlib import Path

from ..config import discover_repo_root

DEFAULT_RUBRIC_PROFILE = "clinical_answer_scoring"
NOTE_GENERATION_PROFILE = "clinical_note_generation"
SUPPORTED_RUBRIC_PROFILES = (DEFAULT_RUBRIC_PROFILE, NOTE_GENERATION_PROFILE)

PDSQI9_CHECKLIST_KEYS: tuple[str, ...] = (
    "accurate_chronology",
    "regimen_trajectory_coherent",
    "lab_and_vl_synthesis",
    "gap_handling_natural",
    "demographic_and_pediatric_fit",
    "succinct_non_boilerplate",
    "organized_and_comprehensible",
    "non_stigmatizing",
)

_CHECKOUT_ROOT = discover_repo_root(Path(__file__))
_CHECKOUT_SCORING_DIR = _CHECKOUT_ROOT / ".claude" / "skills" / "clinical-answer-scoring"


def normalize_rubric_profile(profile: str | None) -> str:
    """Validate and normalize a rubric profile identifier."""
    clean = str(profile or DEFAULT_RUBRIC_PROFILE).strip()
    if not clean:
        return DEFAULT_RUBRIC_PROFILE
    if clean not in SUPPORTED_RUBRIC_PROFILES:
        raise ValueError(
            f"Unsupported rubric profile {clean!r}; expected one of {SUPPORTED_RUBRIC_PROFILES}"
        )
    return clean


def run_rubric_profile(run_dir: Path | str | None) -> str:
    """Resolve `rubric_profile` from `<run_dir>/run_meta.json`, defaulting to answer scoring."""
    if run_dir is None:
        return DEFAULT_RUBRIC_PROFILE
    meta_path = Path(run_dir) / "run_meta.json"
    if not meta_path.is_file():
        return DEFAULT_RUBRIC_PROFILE
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return DEFAULT_RUBRIC_PROFILE
    if isinstance(meta, dict) and meta.get("rubric_profile"):
        return normalize_rubric_profile(str(meta["rubric_profile"]))
    return DEFAULT_RUBRIC_PROFILE


def profile_brief_relpath(profile: str | None = None) -> str:
    """Portable relative path recorded in judge session cards."""
    resolved = normalize_rubric_profile(profile)
    if resolved == NOTE_GENERATION_PROFILE:
        return "clinical_note_generation/judge.txt"
    return ".claude/skills/clinical-answer-scoring/judge.md"


def _read_scoring_asset_bytes(
    checkout_name: str,
    packaged_name: str,
    *,
    profile: str = DEFAULT_RUBRIC_PROFILE,
) -> bytes:
    resolved = normalize_rubric_profile(profile)
    if resolved == DEFAULT_RUBRIC_PROFILE:
        checkout_file = _CHECKOUT_SCORING_DIR / checkout_name
        if checkout_file.is_file():
            return checkout_file.read_bytes()
        pkg = resources.files("clinical_eval_core.resources.clinical_answer_scoring")
        return pkg.joinpath(packaged_name).read_bytes()
    pkg = resources.files(f"clinical_eval_core.resources.{resolved}")
    return pkg.joinpath(packaged_name).read_bytes()


def read_judge_brief_bytes(profile: str = DEFAULT_RUBRIC_PROFILE) -> bytes:
    """Return raw UTF-8 bytes of the active profile's judge brief."""
    return _read_scoring_asset_bytes("judge.md", "judge.txt", profile=profile)


def read_judge_brief_text(profile: str = DEFAULT_RUBRIC_PROFILE) -> str:
    """Return UTF-8 text of the active profile's judge brief."""
    return read_judge_brief_bytes(profile=profile).decode("utf-8")


def read_rubric_bytes(profile: str = DEFAULT_RUBRIC_PROFILE) -> bytes:
    """Return raw UTF-8 bytes of the active profile's rubric."""
    return _read_scoring_asset_bytes("rubric.md", "rubric.txt", profile=profile)


def read_rubric_text(profile: str = DEFAULT_RUBRIC_PROFILE) -> str:
    """Return UTF-8 text of the active profile's rubric."""
    return read_rubric_bytes(profile=profile).decode("utf-8")


def read_pairwise_brief_text() -> str:
    """Return UTF-8 text of the blinded pairwise longitudinal note comparison brief."""
    pkg = resources.files("clinical_eval_core.resources.clinical_note_generation")
    return pkg.joinpath("pairwise.txt").read_bytes().decode("utf-8")


def read_reverse_extract_brief_text() -> str:
    """Return UTF-8 text of the blind reverse clinical extraction brief."""
    pkg = resources.files("clinical_eval_core.resources.clinical_note_generation")
    return pkg.joinpath("reverse_extract.txt").read_bytes().decode("utf-8")
