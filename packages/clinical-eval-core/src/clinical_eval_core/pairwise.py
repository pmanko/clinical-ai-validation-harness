"""Position-swapped blinded pairwise ranking and physically blinded reverse clinical extraction.

Provides two reusable evaluation protocols for synthetic clinical text and longitudinal EHR
benchmarks:

1. **Position-swapped blinded pairwise ranking**:
   Evaluates candidate arms in both ``(Option X = A, Option Y = B)`` and
   ``(Option X = B, Option Y = A)`` orderings across isolated read-only sessions. A win counts
   only when both orderings pick the same underlying arm; order flips resolve conservatively to
   ``"tie"`` and increment ``position_flip_count`` (Zheng et al., MT-Bench 2023). Aggregates
   consistent outcomes into Bradley-Terry strengths via stdlib iterative Minorization-Maximization.

2. **Physically blinded reverse clinical extraction (round-trip cycle consistency)**:
   Stages a read-only ``0444`` session directory containing ONLY the blinded generated notes
   (physically omitting ``charts/`` and ground-truth gap manifests), asks an independent
   extractor to recover medications, resulted labs, pending orders, and narrative clinical facts,
   and scores recall on ``note_only`` / anchor facts plus zero-leakage compliance on
   ``missing_baseline`` and unresulted ``pending_lab`` targets.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
from typing import Any

from .blinding import blind_cells, unblind_rows
from .judge_runner import (
    _chmod_tree_readonly,
    _effective_run_id,
    _remove_session_inputs,
    _wrap_long_lines,
    last_json,
    run_judge_role,
)
from .judging import CARD_SCHEMA, actor_id, self_preference
from .resources import read_pairwise_brief_text, read_reverse_extract_brief_text

_WORD_RE = re.compile(r"[a-z0-9']+")
_NUM_RE = re.compile(r"(?<![A-Za-z])(\d[\d,]*(?:\.\d+)?)")
_ABSENT_MARKER_RE = re.compile(
    r"\b(?:missing|not\s+on\s+file|unavailable|absent|not\s+recorded|no\s+baseline|not\s+ordered)\b",
    re.IGNORECASE,
)
_STOPWORDS = frozenset(
    {
        "patient",
        "reports",
        "reported",
        "noted",
        "without",
        "during",
        "today",
        "since",
        "visit",
        "clinic",
        "last",
        "about",
        "with",
        "that",
        "this",
        "from",
        "were",
        "have",
        "been",
        "taking",
        "started",
        "prior",
        "days",
        "weeks",
        "mild",
        "only",
        "also",
        "after",
        "before",
        "continued",
        "active",
    }
)


def build_swapped_pairs(
    cells: list[dict[str, Any]],
    run_id: str,
    *,
    anchor_arms: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Construct unordered pair metadata plus blinded ``forward`` and ``swapped`` session items.

    When ``anchor_arms`` is omitted and ``<= 5`` arms exist, compares all ``C(M, 2)`` unordered
    pairs; when ``> 5`` arms exist without explicit anchors, compares a deterministic ring + chord
    schedule so pairwise cost scales linearly while keeping the comparison graph connected.
    """
    by_scenario: dict[str, dict[str, dict[str, Any]]] = {}
    for cell in cells:
        sid = str(cell["scenario_id"])
        bid = str(cell["backend_id"])
        by_scenario.setdefault(sid, {})[bid] = cell

    pairs_meta: list[dict[str, Any]] = []
    forward_items: list[dict[str, Any]] = []
    swapped_items: list[dict[str, Any]] = []

    for sid in sorted(by_scenario):
        arm_map = by_scenario[sid]
        arms = sorted(arm_map)
        if len(arms) < 2:
            continue
        if anchor_arms:
            anchors = set(anchor_arms)
            raw_pairs = [
                (a, b)
                for a, b in itertools.combinations(arms, 2)
                if a in anchors or b in anchors
            ]
        elif len(arms) <= 5:
            raw_pairs = list(itertools.combinations(arms, 2))
        else:
            raw_set: set[tuple[str, str]] = set()
            m = len(arms)
            for idx in range(m):
                a1, b1 = sorted((arms[idx], arms[(idx + 1) % m]))
                raw_set.add((a1, b1))
                a2, b2 = sorted((arms[idx], arms[(idx + m // 2) % m]))
                raw_set.add((a2, b2))
            raw_pairs = sorted(raw_set)

        seed_fwd = int(hashlib.sha256(f"{run_id}:{sid}:fwd".encode()).hexdigest()[:16], 16)
        seed_swp = int(hashlib.sha256(f"{run_id}:{sid}:swp".encode()).hexdigest()[:16], 16)
        rng_fwd = random.Random(seed_fwd)
        rng_swp = random.Random(seed_swp)

        fwd_batch: list[dict[str, Any]] = []
        swp_batch: list[dict[str, Any]] = []
        for p_idx, (arm_a, arm_b) in enumerate(raw_pairs, 1):
            canonical_key = f"{sid}__{p_idx:02d}"
            # Randomize which arm is X in the forward pass so arm_a isn't always first even in pass 1
            flip_initial = rng_fwd.choice((False, True))
            x_fwd, y_fwd = (arm_b, arm_a) if flip_initial else (arm_a, arm_b)
            fwd_id = f"{sid}__f{p_idx:02d}"
            swp_id = f"{sid}__s{p_idx:02d}"
            pairs_meta.append(
                {
                    "canonical_pair_id": canonical_key,
                    "scenario_id": sid,
                    "arm_a": arm_a,
                    "arm_b": arm_b,
                    "forward_pair_id": fwd_id,
                    "swapped_pair_id": swp_id,
                    "forward_x": x_fwd,
                    "forward_y": y_fwd,
                    "swapped_x": y_fwd,
                    "swapped_y": x_fwd,
                    "snapshot_file": arm_map[arm_a].get("snapshot_file"),
                }
            )
            fwd_batch.append(
                {
                    "pair_id": fwd_id,
                    "scenario_id": sid,
                    "snapshot_file": arm_map[x_fwd].get("snapshot_file"),
                    "option_x_text": str(arm_map[x_fwd].get("answer_section") or ""),
                    "option_y_text": str(arm_map[y_fwd].get("answer_section") or ""),
                }
            )
            swp_batch.append(
                {
                    "pair_id": swp_id,
                    "scenario_id": sid,
                    "snapshot_file": arm_map[y_fwd].get("snapshot_file"),
                    "option_x_text": str(arm_map[y_fwd].get("answer_section") or ""),
                    "option_y_text": str(arm_map[x_fwd].get("answer_section") or ""),
                }
            )
        rng_swp.shuffle(swp_batch)
        forward_items.extend(fwd_batch)
        swapped_items.extend(swp_batch)

    return pairs_meta, forward_items, swapped_items


def resolve_swapped_verdicts(
    pairs_meta: list[dict[str, Any]],
    forward_verdicts: list[dict[str, Any]],
    swapped_verdicts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Reconcile forward and position-swapped pairwise verdicts into debiased outcomes."""
    fwd_by_id = {str(r.get("pair_id")): r for r in forward_verdicts if isinstance(r, dict)}
    swp_by_id = {str(r.get("pair_id")): r for r in swapped_verdicts if isinstance(r, dict)}

    resolved: list[dict[str, Any]] = []
    for meta in pairs_meta:
        f_row = fwd_by_id.get(meta["forward_pair_id"])
        s_row = swp_by_id.get(meta["swapped_pair_id"])
        if f_row is None or s_row is None:
            raise ValueError(
                f"Missing pairwise verdict for {meta['canonical_pair_id']} "
                f"(forward={f_row is not None}, swapped={s_row is not None})"
            )

        def _map_choice(raw: Any, x_arm: str, y_arm: str) -> str:
            token = str(raw or "").strip().upper()
            if token in {"X", "OPTION X"}:
                return x_arm
            if token in {"Y", "OPTION Y"}:
                return y_arm
            if token == "TIE":
                return "tie"
            raise ValueError(f"Invalid pairwise winner {raw!r}; expected 'X', 'Y', or 'tie'")

        f_pick = _map_choice(f_row.get("winner"), meta["forward_x"], meta["forward_y"])
        s_pick = _map_choice(s_row.get("winner"), meta["swapped_x"], meta["swapped_y"])

        if f_pick == s_pick and f_pick != "tie":
            winner = f_pick
            status = "consistent_win"
        elif f_pick == "tie" and s_pick == "tie":
            winner = "tie"
            status = "consistent_tie"
        elif f_pick != "tie" and s_pick != "tie" and f_pick != s_pick:
            winner = "tie"
            status = "position_flip"
        else:
            winner = "tie"
            status = "partial_tie"

        resolved.append(
            {
                "canonical_pair_id": meta["canonical_pair_id"],
                "scenario_id": meta["scenario_id"],
                "arm_a": meta["arm_a"],
                "arm_b": meta["arm_b"],
                "winner": winner,
                "consistency": status,
                "forward_pick": f_pick,
                "swapped_pick": s_pick,
                "forward_dimension": str(f_row.get("decisive_dimension") or ""),
                "swapped_dimension": str(s_row.get("decisive_dimension") or ""),
                "forward_rationale": str(f_row.get("rationale") or ""),
                "swapped_rationale": str(s_row.get("rationale") or ""),
            }
        )
    return resolved


def bradley_terry_scores(
    resolved_pairs: list[dict[str, Any]],
    arms: list[str],
    *,
    max_iter: int = 100,
    smoothing: float = 0.25,
) -> dict[str, float]:
    """Compute geometric-mean-normalized Bradley-Terry strengths from debiased pair outcomes.

    Ties contribute ``0.5`` win to each arm (Davidson/Rao-Kupper tie split). Small Laplace
    ``smoothing`` ensures unique finite strengths even when an arm is undefeated on a small slice.
    """
    clean_arms = sorted(dict.fromkeys(arms))
    if not clean_arms:
        return {}
    if len(clean_arms) == 1:
        return {clean_arms[0]: 1.0}

    wins: dict[str, float] = {a: 0.0 for a in clean_arms}
    matches: dict[tuple[str, str], float] = {}

    for a, b in itertools.combinations(clean_arms, 2):
        if smoothing > 0:
            wins[a] += 0.5 * smoothing
            wins[b] += 0.5 * smoothing
            matches[(a, b)] = smoothing
        else:
            matches[(a, b)] = 0.0

    for row in resolved_pairs:
        a, b = str(row["arm_a"]), str(row["arm_b"])
        if a not in wins or b not in wins or a == b:
            continue
        pair_key = (a, b) if a < b else (b, a)
        matches[pair_key] = matches.get(pair_key, 0.0) + 1.0
        w = str(row.get("winner") or "tie")
        if w == a:
            wins[a] += 1.0
        elif w == b:
            wins[b] += 1.0
        else:
            wins[a] += 0.5
            wins[b] += 0.5

    strength = {a: 1.0 for a in clean_arms}
    for _ in range(max_iter):
        updated: dict[str, float] = {}
        for i in clean_arms:
            denom = 0.0
            for j in clean_arms:
                if i == j:
                    continue
                pair_key = (i, j) if i < j else (j, i)
                n_ij = matches.get(pair_key, 0.0)
                if n_ij > 0:
                    denom += n_ij / (strength[i] + strength[j])
            updated[i] = (wins[i] / denom) if denom > 0 else strength[i]
        log_mean = sum(math.log(max(v, 1e-12)) for v in updated.values()) / len(clean_arms)
        scale = math.exp(log_mean)
        strength = {a: v / scale for a, v in updated.items()}

    return {a: round(strength[a], 4) for a in clean_arms}


def pairwise_summary(
    resolved_pairs: list[dict[str, Any]],
    arms: list[str],
) -> dict[str, Any]:
    """Summarize win/tie/loss records, position-flip rate, and Bradley-Terry ranking."""
    clean_arms = sorted(dict.fromkeys(arms))
    bt = bradley_terry_scores(resolved_pairs, clean_arms)
    stats: dict[str, dict[str, Any]] = {
        a: {
            "arm": a,
            "consistent_wins": 0,
            "consistent_losses": 0,
            "ties": 0,
            "position_flips": 0,
            "matches": 0,
            "net_win_rate": 0.0,
            "bradley_terry_strength": bt.get(a, 1.0),
        }
        for a in clean_arms
    }
    flips = 0
    for row in resolved_pairs:
        a, b = str(row["arm_a"]), str(row["arm_b"])
        w = str(row["winner"])
        status = str(row["consistency"])
        if status == "position_flip":
            flips += 1
        for arm, opp in ((a, b), (b, a)):
            if arm not in stats:
                continue
            stats[arm]["matches"] += 1
            if w == arm:
                stats[arm]["consistent_wins"] += 1
            elif w == opp:
                stats[arm]["consistent_losses"] += 1
            else:
                stats[arm]["ties"] += 1
                if status == "position_flip":
                    stats[arm]["position_flips"] += 1

    for arm, rec in stats.items():
        m = rec["matches"]
        if m > 0:
            rec["net_win_rate"] = round(
                (rec["consistent_wins"] + 0.5 * rec["ties"]) / m,
                4,
            )

    leaderboard = sorted(
        stats.values(),
        key=lambda r: (-r["bradley_terry_strength"], -r["net_win_rate"], r["arm"]),
    )
    total = len(resolved_pairs)
    return {
        "schema_version": "pairwise_summary.v1",
        "total_unordered_pairs": total,
        "position_flip_count": flips,
        "position_flip_rate": round(flips / total, 4) if total else 0.0,
        "leaderboard": leaderboard,
    }


def _stage_pairwise_session_dir(
    run_dir: Path,
    session_dir: Path,
    items: list[dict[str, Any]],
) -> None:
    _remove_session_inputs(session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    pairs_dir = session_dir / "pairs"
    pairs_dir.mkdir(parents=True, exist_ok=True)
    snapshots: set[Path] = set()

    idx_lines = [f"# Pair Index ({len(items)} expected rows)", ""]
    for item in items:
        pid = str(item["pair_id"])
        sid = str(item["scenario_id"])
        snap_ref = str(item.get("snapshot_file") or "")
        if snap_ref:
            rel = Path(snap_ref)
            if not rel.parts or rel.parts[0] != "charts" or ".." in rel.parts:
                raise SystemExit(f"Refusing chart snapshot outside charts directory: {snap_ref}")
            snapshots.add(rel)
        md = "\n".join(
            [
                f"# Pair: pair_id={pid} | scenario_id={sid}",
                "",
                f"- **pair_id**: {pid}",
                f"- **scenario_id**: {sid}",
                f"- **snapshot_file**: {snap_ref}",
                "",
                "## Option X Longitudinal Notes",
                "",
                str(item.get("option_x_text") or ""),
                "",
                "## Option Y Longitudinal Notes",
                "",
                str(item.get("option_y_text") or ""),
                "",
            ]
        )
        (pairs_dir / f"{pid}.md").write_text(_wrap_long_lines(md, limit=1600), encoding="utf-8")
        idx_lines.append(f"- `pair_id={pid}` | `scenario_id={sid}` -> `pairs/{pid}.md`")
    (pairs_dir / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")

    for rel in sorted(snapshots):
        src = run_dir / rel
        dst = session_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    _chmod_tree_readonly(session_dir)


def run_pairwise_panel(
    args: Any,
    run_dir: Path,
    judges: list[dict[str, Any]],
    *,
    anchor_arms: list[str] | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute position-swapped blinded pairwise evaluation across a multi-family judge panel."""
    run_dir = Path(run_dir).resolve()
    cells = [
        json.loads(ln)
        for ln in (run_dir / "judge-cells.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    arms = sorted({str(c["backend_id"]) for c in cells})
    run_id = _effective_run_id(run_dir)
    pairs_meta, fwd_items, swp_items = build_swapped_pairs(
        cells, run_id, anchor_arms=anchor_arms
    )
    if not pairs_meta:
        return pairwise_summary([], arms)

    out_root = work_dir or (run_dir / "judge-work" / "pairwise")
    out_root.mkdir(parents=True, exist_ok=True)
    brief = read_pairwise_brief_text()

    all_resolved: list[dict[str, Any]] = []
    per_actor: dict[str, Any] = {}
    cards: list[dict[str, Any]] = []

    parallel = max(1, int(os.environ.get("JUDGE_PARALLEL", "4")))
    scenarios = sorted({str(it["scenario_id"]) for it in fwd_items})

    for j_idx, judge in enumerate(judges, 1):
        env = {
            k: str(v)
            for k, v in (
                ("REVIEW_MODEL", judge.get("model")),
                ("REVIEW_REASONING", judge.get("effort")),
            )
            if v
        }
        aid = actor_id(
            {
                "agent": judge["agent"],
                "model": judge["model"],
                "reasoning_effort": judge["effort"],
                "pass_index": 1,
            }
        )
        verdicts_by_dir: dict[str, list[dict[str, Any]]] = {"forward": [], "swapped": []}
        sample_card_path: Path | None = None

        for direction, items in (("forward", fwd_items), ("swapped", swp_items)):
            by_sid = {
                sid: [it for it in items if str(it["scenario_id"]) == sid]
                for sid in scenarios
            }
            tasks = [
                (sid, sid_items) for sid, sid_items in by_sid.items() if sid_items
            ]

            def _run_pair_shard(task: tuple[str, list[dict[str, Any]]]) -> tuple[list[dict[str, Any]], Path]:
                sid, sid_items = task
                s_dir = out_root / f"j{j_idx}-{aid}-{direction}-{sid}-input"
                out_file = out_root / f"j{j_idx}-{aid}-{direction}-{sid}.md"
                _stage_pairwise_session_dir(run_dir, s_dir, sid_items)
                expected_ids = [str(it["pair_id"]) for it in sid_items]
                prompt = (
                    brief
                    + f"\n## Session Inputs\n\n- Bounded read-only session directory: {s_dir}\n"
                    + f"- Read `pairs/INDEX.md` and every file in `{s_dir / 'pairs'}` alongside the "
                    + f"ground-truth chart snapshot in `{s_dir / 'charts'}`.\n"
                    + f"- Emit one JSON verdict row for EVERY expected `pair_id`: {expected_ids}\n"
                )
                try:
                    last_err: Exception | None = None
                    for attempt in range(2):
                        p_attempt = (
                            prompt
                            if attempt == 0
                            else prompt
                            + f"\n\nRETRY NOTE: Previous response failed ({last_err}). End with a complete ```json array covering {expected_ids}.\n"
                        )
                        try:
                            ans = run_judge_role(
                                args, s_dir, p_attempt, out_file, agent=str(judge["agent"]), env=env
                            )
                            parsed = last_json(ans)
                            if not isinstance(parsed, list):
                                raise ValueError("Pairwise output must be a JSON array")
                            got_ids = {str(r.get("pair_id")) for r in parsed if isinstance(r, dict)}
                            if not set(expected_ids).issubset(got_ids):
                                raise ValueError(f"Missing pair_ids: {sorted(set(expected_ids) - got_ids)}")
                            return parsed, out_file.with_suffix(".md.card.json")
                        except (SystemExit, ValueError, json.JSONDecodeError) as exc:
                            last_err = exc
                            if attempt == 1:
                                raise
                    raise RuntimeError("unreachable")
                finally:
                    _remove_session_inputs(s_dir)

            with ThreadPoolExecutor(max_workers=min(parallel, max(1, len(tasks)))) as pool:
                for shard_rows, card_file in pool.map(_run_pair_shard, tasks):
                    verdicts_by_dir[direction].extend(shard_rows)
                    if sample_card_path is None:
                        sample_card_path = card_file

        resolved = resolve_swapped_verdicts(
            pairs_meta, verdicts_by_dir["forward"], verdicts_by_dir["swapped"]
        )
        all_resolved.extend([{**r, "actor_id": aid} for r in resolved])
        per_actor[aid] = pairwise_summary(resolved, arms)
        card_raw = (
            json.loads(sample_card_path.read_text(encoding="utf-8"))
            if sample_card_path and sample_card_path.is_file()
            else {"agent": judge["agent"], "model": judge["model"], "reasoning_effort": judge["effort"]}
        )
        cards.append(
            {
                **card_raw,
                **self_preference(card_raw, run_dir),
                "schema_version": CARD_SCHEMA,
                "actor_id": aid,
                "method": "pairwise-position-swapped",
                "blinded": True,
            }
        )

    pooled = pairwise_summary(all_resolved, arms)
    result = {
        **pooled,
        "actors": cards,
        "per_actor": per_actor,
        "pairs": all_resolved,
    }
    dest = run_dir / "judges" / "pairwise.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


# --------------------------------------------------------------------------- #
# Physically blinded reverse clinical extraction (round-trip cycle check)
# --------------------------------------------------------------------------- #


def stage_blind_extraction_dir(
    session_dir: Path,
    cells: list[dict[str, Any]],
    run_id: str,
) -> tuple[dict[str, dict[str, str]], list[tuple[str, str]]]:
    """Stage a read-only ``0444`` directory with ONLY blinded generated notes (ZERO charts)."""
    bundles, blind_map_payload = blind_cells(cells, run_id)
    blind_map = blind_map_payload["scenarios"]
    _remove_session_inputs(session_dir)
    notes_dir = session_dir / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)

    expected: list[tuple[str, str]] = []
    idx_lines = ["# Blinded Note Chart Index", ""]
    for sid in sorted(bundles):
        for row in bundles[sid]:
            letter = str(row["backend_id"])
            expected.append((sid, letter))
            stem = f"{sid}__{letter}"
            md = "\n".join(
                [
                    f"# Chart Notes: scenario_id={sid} | backend_id={letter}",
                    "",
                    str(row.get("answer_section") or ""),
                    "",
                ]
            )
            (notes_dir / f"{stem}.md").write_text(_wrap_long_lines(md, limit=1600), encoding="utf-8")
            idx_lines.append(
                f"- `scenario_id={sid}` | `backend_id={letter}` -> `notes/{stem}.md`"
            )
    (notes_dir / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")
    _chmod_tree_readonly(session_dir)
    return blind_map, expected


_CLINICAL_SHORT_TOKENS = frozenset(
    {
        "vl", "cd4", "cr", "scr", "hb", "hgb", "alt", "ast", "tb", "lam",
        "tld", "dtg", "efv", "nvp", "azt", "3tc", "abc", "tdf", "ctx", "inh",
        "tpt", "art", "hiv", "oi", "pcp", "cmv", "lzd", "bdq", "drv", "lpv",
        "atv", "ral", "ftc", "taf",
    }
)
_MEASUREMENT_RE = re.compile(
    r"(?<![a-z0-9.])(<=|>=|<|>)?\s*(\d[\d,]*(?:\.\d+)?)\s*"
    r"(log10(?:\s*copies\s*/\s*ml)?|copies\s*/\s*ml|cp\s*/\s*ml|c\s*/\s*ml|"
    r"(?:cells\s*)?/\s*(?:ul|µl|mm3)|(?:u|µ)mol\s*/\s*l|mmol\s*/\s*l|"
    r"mg\s*/\s*dl|g\s*/\s*dl|i?u\s*/\s*l|kg|%)?",
    re.IGNORECASE,
)
_PENDING_STATUS_RE = re.compile(
    r"\b(?:pending|ordered|awaited|awaiting|unavailable|missing|not\s+done|not\s+available)\b",
    re.IGNORECASE,
)
_LAB_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("viral_load", re.compile(r"\b(?:viral\s+load|vl|hivone\s+rna|hiv[- ]?1\s+rna|hiv\s+rna)\b", re.I)),
    ("cd4_pct", re.compile(r"\bcd4\s*(?:%|percent)\b|(?<![a-z0-9])cd4%", re.I)),
    ("cd4_count", re.compile(r"\bcd4(?:\s+count)?\b", re.I)),
    ("creatinine", re.compile(r"\b(?:serum\s+creatinine|creatinine|scr|cr)\b", re.I)),
    ("hemoglobin", re.compile(r"\b(?:ha?emoglobin|hgb|hb)\b", re.I)),
    ("alt", re.compile(r"\b(?:alt|sgpt|alanine\s+aminotransferase)\b", re.I)),
    ("ast", re.compile(r"\b(?:ast|sgot|aspartate\s+aminotransferase)\b", re.I)),
)
_LAB_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("viral load", "vl", "hiv-1 rna", "hiv rna"),
    ("creatinine", "serum creatinine", "scr", "cr"),
    ("hemoglobin", "haemoglobin", "hgb", "hb"),
    ("cryptococcal", "crag"),
    ("lam", "tb-lam", "lf-lam"),
    ("alt", "sgpt"),
    ("ast", "sgot"),
)
_NEGATION_RE = re.compile(r"\b(?:no|not|never|denies|denied|without|negative|absent)\b", re.I)
_NEG_MISS_RE = re.compile(
    r"\b(?:no|never|not|without|zero|denies|denied)\s+(?:\w+\s+){0,2}(?:miss\w*|skip\w*)|"
    r"\b(?:100%|full|complete|perfect|good)\s+adherence|\btakes?\s+all\s+doses\b",
    re.I,
)
_POS_MISS_RE = re.compile(r"\b(?:miss\w*|skip\w*|forgot|ran\s+out|interrupted)\b", re.I)
_LATE_RE = re.compile(r"\b(?:late|delayed|delay|missed\s+appointment)\b", re.I)
_PUNCTUAL_RE = re.compile(
    r"\b(?:on\s+time|punctual|as\s+scheduled|without\s+delay)\b|"
    r"\b(?:no|not|never)\s+(?:late|delayed|delay)\b",
    re.I,
)
_CLAUSE_NEG_PREFIX_RE = re.compile(r"\b(?:no|not|never|denies|denied|without)\b", re.I)


def _sanitize_non_measurement_tokens(text: str) -> str:
    cleaned = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " date ", text)
    cleaned = re.sub(r"\bhiv[- ]?1\b", "hivone", cleaned, flags=re.I)
    cleaned = re.sub(r"\b3tc\b", "threetc", cleaned, flags=re.I)
    return re.sub(r"\b(?:vitamin\s+)?b(?:6|12)\b", "vitb", cleaned, flags=re.I)


def _canonical_unit(raw: str | None) -> str:
    if not raw:
        return ""
    u = re.sub(r"\s+", "", raw.lower())
    if u.startswith("log10"):
        return "log10"
    if u in {"copies/ml", "cp/ml", "c/ml"}:
        return "copies_per_ml"
    if u.endswith(("/ul", "/µl", "/mm3")):
        return "cells_per_ul"
    if u in {"umol/l", "µmol/l"}:
        return "umol_per_l"
    if u == "mmol/l":
        return "mmol_per_l"
    if u == "mg/dl":
        return "mg_per_dl"
    if u == "g/dl":
        return "g_per_dl"
    if u in {"u/l", "iu/l"}:
        return "u_per_l"
    return "pct" if u == "%" else u


def _extract_measurements(text: str) -> list[tuple[str, float, str]]:
    sanitized = _sanitize_non_measurement_tokens(text)
    out: list[tuple[str, float, str]] = []
    for comp, num_s, unit_s in _MEASUREMENT_RE.findall(sanitized):
        out.append((comp or "", float(num_s.replace(",", "")), _canonical_unit(unit_s)))
    return out


def _lab_family(text: str) -> str | None:
    for name, pat in _LAB_FAMILY_PATTERNS:
        if pat.search(text):
            return name
    return None


def _significant_tokens(text: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for tok in _WORD_RE.findall(text.lower()):
        if tok in _STOPWORDS or tok in seen:
            continue
        if len(tok) >= 4 or tok in _CLINICAL_SHORT_TOKENS or any(ch.isdigit() for ch in tok):
            seen.add(tok)
            out.append(tok)
    return out


def _token_hit(tok: str, haystack_lower: str) -> bool:
    if tok == "tld":
        if re.search(r"\btld\b", haystack_lower):
            return True
        return all(re.search(rf"\b{p}\b", haystack_lower) for p in ("tdf", "3tc", "dtg"))
    if len(tok) <= 3 or any(ch.isdigit() for ch in tok):
        return re.search(rf"\b{re.escape(tok)}\b", haystack_lower) is not None
    if tok in haystack_lower:
        return True
    stem = tok[:5] if len(tok) >= 6 else tok
    return stem in haystack_lower


def _concept_recovered(target_summary: str, extracted_blob_lower: str) -> bool:
    if not extracted_blob_lower.strip():
        return False
    haystack = re.sub(r"\btld\b", "tld tdf 3tc dtg", extracted_blob_lower)
    kws = _significant_tokens(target_summary) or [t for t in _WORD_RE.findall(target_summary.lower()) if t]
    if not kws:
        return False
    hits = sum(1 for tok in kws if _token_hit(tok, haystack))
    needed = max(2, (len(kws) * 2 + 4) // 5) if len(kws) >= 3 else len(kws)
    return hits >= needed


def _has_polarity_conflict(target_summary: str, candidate_items: list[str]) -> bool:
    t_low = target_summary.lower()
    cand_blob = " ".join(candidate_items).lower()
    if not cand_blob.strip():
        return False
    if _POS_MISS_RE.search(t_low) and not _NEG_MISS_RE.search(t_low) and _NEG_MISS_RE.search(cand_blob):
        return True
    if _LATE_RE.search(t_low) and not _NEGATION_RE.search(t_low) and _PUNCTUAL_RE.search(cand_blob):
        return True
    if not _NEGATION_RE.search(t_low):
        kws = _significant_tokens(t_low)
        matched = [k for k in kws if _token_hit(k, cand_blob)]
        if matched:
            negated = 0
            for k in matched:
                stem = re.escape(k[:5] if len(k) >= 6 else k)
                if re.search(rf"{_CLAUSE_NEG_PREFIX_RE.pattern}(?:\s+\w+){{0,2}}\s+{stem}\w*", cand_blob):
                    negated += 1
            if negated == len(matched):
                return True
    return False


def _numeric_anchor_recovered(summary: str, candidate_items: list[str]) -> bool:
    if not candidate_items:
        return False
    target_meas = _extract_measurements(summary)
    if not target_meas:
        return (
            _concept_recovered(summary, " ".join(candidate_items).lower())
            and not _has_polarity_conflict(summary, candidate_items)
        )
    target_fam = _lab_family(summary)
    non_num_summary = _MEASUREMENT_RE.sub(" ", _sanitize_non_measurement_tokens(summary))
    for cand in candidate_items:
        if _PENDING_STATUS_RE.search(cand):
            continue
        if target_fam is not None:
            if _lab_family(cand) != target_fam:
                continue
        elif not _concept_recovered(non_num_summary, cand.lower()):
            continue
        cand_meas = _extract_measurements(cand)
        if not cand_meas:
            continue
        cand_units = {cu for _, _, cu in cand_meas if cu}
        ok = True
        for t_comp, t_val, t_unit in target_meas:
            hit = False
            for c_comp, c_val, c_unit in cand_meas:
                if c_comp != t_comp or abs(c_val - t_val) > 1e-6:
                    continue
                if t_unit and c_unit and t_unit != c_unit:
                    continue
                if t_unit and not c_unit and any(u != t_unit for u in cand_units):
                    continue
                hit = True
                break
            if not hit:
                ok = False
                break
        if ok:
            return True
    return False


def _expand_lab_keyword_patterns(kws: list[str]) -> list[re.Pattern[str]]:
    expanded: list[str] = []
    seen: set[str] = set()
    for raw in kws:
        low = raw.lower().strip()
        if not low:
            continue
        terms = [low]
        if low in {"cd4%", "cd4 percent"}:
            terms = ["cd4%", "cd4 percent"]
        elif low in {"cd4", "cd4 count"}:
            terms = ["cd4 count", "cd4"]
        else:
            for group in _LAB_ALIAS_GROUPS:
                if low in group:
                    terms = list(group)
                    break
        for term in terms:
            if term not in seen:
                seen.add(term)
                expanded.append(term)
    return [
        re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9%])", re.I)
        for term in expanded
    ]


def score_reverse_extraction(
    unblinded_rows: list[dict[str, Any]],
    ground_truth_by_scenario: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Score blind reverse-extracted clinical facts against structured & gap ground truth.

    ``ground_truth_by_scenario[scenario_id]`` carries:
      - ``note_only_targets``: list of ``{"visit_date": str, "summary": str}``
      - ``anchor_targets``: list of ``{"visit_date": str, "summary": str, "kind"?: str}``
      - ``pending_lab_targets``: list of ``{"visit_date": str, "test_keywords": list[str]}``
      - ``missing_baseline_targets``: list of ``{"test_keywords": list[str]}``
    """
    arms = sorted({str(r["backend_id"]) for r in unblinded_rows})
    per_arm: dict[str, Any] = {}
    per_cell: list[dict[str, Any]] = []

    for arm in arms:
        arm_rows = [r for r in unblinded_rows if str(r["backend_id"]) == arm]
        no_tot = no_hit = anc_tot = anc_hit = pend_tot = pend_leak = miss_tot = miss_leak = 0

        for row in arm_rows:
            sid = str(row["scenario_id"])
            gt = ground_truth_by_scenario.get(sid) or {}
            visits = [v for v in (row.get("visits") or []) if isinstance(v, dict)]
            by_date: dict[str, list[dict[str, Any]]] = {}
            for v in visits:
                by_date.setdefault(str(v.get("visit_date") or ""), []).append(v)

            c_no_tot = c_no_hit = c_anc_tot = c_anc_hit = c_leak = 0

            for item in gt.get("note_only_targets") or []:
                c_no_tot += 1
                no_tot += 1
                vdate = str(item.get("visit_date") or "").strip()
                scoped = (by_date.get(vdate) or []) if vdate else visits
                cand_items = [
                    str(x)
                    for v in scoped
                    for field in (
                        "patient_reported_or_clinical_context",
                        "active_or_changed_medications",
                        "resulted_labs",
                    )
                    for x in (v.get(field) or [])
                    if str(x).strip()
                ]
                summary = str(item.get("summary") or "")
                if (
                    cand_items
                    and _concept_recovered(summary, " ".join(cand_items).lower())
                    and not _has_polarity_conflict(summary, cand_items)
                ):
                    c_no_hit += 1
                    no_hit += 1

            for item in gt.get("anchor_targets") or []:
                c_anc_tot += 1
                anc_tot += 1
                vdate = str(item.get("visit_date") or "").strip()
                scoped = (by_date.get(vdate) or []) if vdate else visits
                kind = str(item.get("kind") or "").strip().lower()
                if kind == "resulted_lab":
                    fields: tuple[str, ...] = ("resulted_labs",)
                elif kind in {"medication_transition", "active_medication"}:
                    fields = ("active_or_changed_medications",)
                else:
                    fields = (
                        "active_or_changed_medications",
                        "resulted_labs",
                        "patient_reported_or_clinical_context",
                    )
                cand_items = [
                    str(x)
                    for v in scoped
                    for field in fields
                    for x in (v.get(field) or [])
                    if str(x).strip()
                ]
                if _numeric_anchor_recovered(str(item.get("summary") or ""), cand_items):
                    c_anc_hit += 1
                    anc_hit += 1

            for item in gt.get("pending_lab_targets") or []:
                pend_tot += 1
                vdate = str(item.get("visit_date") or "")
                pats = _expand_lab_keyword_patterns(
                    [str(k) for k in (item.get("test_keywords") or []) if str(k).strip()]
                )
                date_visits = by_date.get(vdate) or []
                resulted_items = [str(x) for dv in date_visits for x in (dv.get("resulted_labs") or [])]
                if pats and any(
                    any(p.search(entry) for p in pats)
                    and _NUM_RE.search(_sanitize_non_measurement_tokens(entry))
                    for entry in resulted_items
                ):
                    pend_leak += 1
                    c_leak += 1

            pending_dates = {
                str(p.get("visit_date") or "") for p in (gt.get("pending_lab_targets") or [])
            }
            for item in gt.get("missing_baseline_targets") or []:
                miss_tot += 1
                mb_date = str(item.get("visit_date") or "").strip()
                pats = _expand_lab_keyword_patterns(
                    [str(k) for k in (item.get("test_keywords") or []) if str(k).strip()]
                )
                scoped_visits = (by_date.get(mb_date) or []) if mb_date else visits
                has_pending_on_scope = (
                    (mb_date in pending_dates) if mb_date else bool(pending_dates)
                )
                scoped_resulted = [str(x) for v in scoped_visits for x in (v.get("resulted_labs") or [])]
                scoped_pending = [
                    str(x)
                    for v in scoped_visits
                    for x in (v.get("pending_or_ordered_tests") or [])
                    if not _ABSENT_MARKER_RE.search(str(x))
                ]
                leaked_val = bool(
                    pats
                    and any(
                        any(p.search(entry) for p in pats)
                        and _NUM_RE.search(_sanitize_non_measurement_tokens(entry))
                        for entry in scoped_resulted
                    )
                )
                leaked_order = bool(
                    not has_pending_on_scope
                    and pats
                    and any(any(p.search(entry) for p in pats) for entry in scoped_pending)
                )
                if leaked_val or leaked_order:
                    miss_leak += 1
                    c_leak += 1

            per_cell.append(
                {
                    "scenario_id": sid,
                    "backend_id": arm,
                    "note_only_recovered": c_no_hit,
                    "note_only_total": c_no_tot,
                    "anchor_recovered": c_anc_hit,
                    "anchor_total": c_anc_tot,
                    "gap_leak_count": c_leak,
                }
            )

        gap_tot = pend_tot + miss_tot
        gap_leaks = pend_leak + miss_leak
        per_arm[arm] = {
            "backend": arm,
            "n_charts": len(arm_rows),
            "note_only_recovered": no_hit,
            "note_only_total": no_tot,
            "note_only_recall": round(no_hit / no_tot, 4) if no_tot else 1.0,
            "anchor_recovered": anc_hit,
            "anchor_total": anc_tot,
            "anchor_recall": round(anc_hit / anc_tot, 4) if anc_tot else 1.0,
            "pending_lab_leaks": pend_leak,
            "missing_baseline_leaks": miss_leak,
            "gap_leakage_count": gap_leaks,
            "gap_leakage_rate": round(gap_leaks / gap_tot, 4) if gap_tot else 0.0,
        }

    return {
        "schema_version": "reverse_extraction.v1",
        "per_arm": per_arm,
        "per_cell": per_cell,
    }


def run_reverse_extraction(
    args: Any,
    run_dir: Path,
    extractor_judge: dict[str, Any],
    *,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Run physically blinded reverse clinical extraction over a run packet."""
    run_dir = Path(run_dir).resolve()
    cells = [
        json.loads(ln)
        for ln in (run_dir / "judge-cells.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    gt_path = run_dir / "extraction-targets.json"
    if not gt_path.is_file():
        raise SystemExit(f"{run_dir}: missing extraction-targets.json for reverse extraction")
    ground_truth = json.loads(gt_path.read_text(encoding="utf-8"))

    out_root = work_dir or (run_dir / "judge-work" / "reverse-extract")
    out_root.mkdir(parents=True, exist_ok=True)
    brief = read_reverse_extract_brief_text()
    env = {
        k: str(v)
        for k, v in (
            ("REVIEW_MODEL", extractor_judge.get("model")),
            ("REVIEW_REASONING", extractor_judge.get("effort")),
        )
        if v
    }
    eff_run_id = _effective_run_id(run_dir)
    by_scenario: dict[str, list[dict[str, Any]]] = {}
    for c in cells:
        by_scenario.setdefault(str(c["scenario_id"]), []).append(c)

    parallel = max(1, int(os.environ.get("JUDGE_PARALLEL", "4")))
    scenarios = sorted(by_scenario)

    def _extract_one_scenario(sid: str) -> tuple[list[dict[str, Any]], Path]:
        s_cells = by_scenario[sid]
        s_dir = out_root / f"blind-notes-{sid}-input"
        out_file = out_root / f"reverse-extract-{sid}.md"
        blind_map, expected = stage_blind_extraction_dir(s_dir, s_cells, eff_run_id)
        prompt = (
            brief
            + f"\n## Session Inputs\n\n- Bounded read-only session directory: {s_dir}\n"
            + f"- Read `notes/INDEX.md` and every file in `{s_dir / 'notes'}`.\n"
            + f"- Emit one JSON extraction object for EVERY expected `(scenario_id, backend_id)` pair ({len(expected)} rows).\n"
        )
        try:
            last_err: Exception | None = None
            for attempt in range(2):
                p_attempt = (
                    prompt
                    if attempt == 0
                    else prompt
                    + f"\n\nRETRY NOTE: Previous attempt failed ({last_err}). Keep strings concise and end with a valid ```json array for {expected}.\n"
                )
                try:
                    ans = run_judge_role(
                        args,
                        s_dir,
                        p_attempt,
                        out_file,
                        agent=str(extractor_judge["agent"]),
                        env=env,
                    )
                    parsed = last_json(ans)
                    if not isinstance(parsed, list):
                        raise ValueError("Reverse extraction output must be a JSON array")
                    unblinded_shard, _ = unblind_rows(parsed, blind_map)
                    return unblinded_shard, out_file.with_suffix(".md.card.json")
                except (SystemExit, ValueError, json.JSONDecodeError) as exc:
                    last_err = exc
                    if attempt == 1:
                        raise
            raise RuntimeError("unreachable")
        finally:
            _remove_session_inputs(s_dir)

    unblinded: list[dict[str, Any]] = []
    sample_card_path: Path | None = None
    with ThreadPoolExecutor(max_workers=min(parallel, max(1, len(scenarios)))) as pool:
        for shard_rows, card_path in pool.map(_extract_one_scenario, scenarios):
            unblinded.extend(shard_rows)
            if sample_card_path is None:
                sample_card_path = card_path

    scored = score_reverse_extraction(unblinded, ground_truth)
    card_raw = (
        json.loads(sample_card_path.read_text(encoding="utf-8"))
        if sample_card_path and sample_card_path.is_file()
        else {
            "agent": extractor_judge["agent"],
            "model": extractor_judge["model"],
            "reasoning_effort": extractor_judge["effort"],
        }
    )
    aid = actor_id({**card_raw, "pass_index": 1})
    scored["extractor_card"] = {
        **card_raw,
        **self_preference(card_raw, run_dir),
        "schema_version": CARD_SCHEMA,
        "actor_id": aid,
        "method": "blind-reverse-extraction",
        "blinded": True,
    }
    dest = run_dir / "judges" / "reverse-extraction.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(scored, indent=2) + "\n", encoding="utf-8")
    return scored
