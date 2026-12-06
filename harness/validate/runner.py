"""Replay a comparison set against each backend and write results over the
run-manifest spine.

Backends are iterated SEQUENTIALLY. Product arms select hub-advertised profiles;
explicit low-level experiments may target the local llama.cpp router directly.
Sequencing is for determinism and session isolation — a chat session is per
(patient, user) and opening a new one closes the prior, so concurrent backends
would cross-contaminate sessions.

A result line is a projection referencing run_id — it does NOT re-declare the
manifest's provenance fields (FR-006.3); provenance lives in run_manifest.json.
"""

from __future__ import annotations

import inspect
import json
import os
import re

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol
from uuid import uuid4

from harness.common.jsonl import read_jsonl

from ..metadata import RunManifest, append_event, copy_target_provenance, utc_now_iso, write_manifest
from .bundle import capture_traces, freeze_inputs, load_run_meta
from .context_store import rehydrate_response_envelope
from .hub_trace import load_traces
from .client import ChatResult
from .dataset_provenance import build_dataset_provenance
from .metrics import compute_metrics
from .model_registry import arm_card
from .models import Backend, load_backends, load_comparison_set, load_scenario
from .report import build_report
from .repository import JsonlRepository
from .resolver import resolve_backends


def resolve_hardware_metadata(
    hardware_metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve optional serving hardware and concurrency metadata for run_meta.json."""
    if hardware_metadata:
        return dict(hardware_metadata)
    env_map = {
        "tier": os.getenv("VALIDATE_HARDWARE_TIER"),
        "gpu": os.getenv("VALIDATE_HARDWARE_GPU"),
        "vram_gb": os.getenv("VALIDATE_HARDWARE_VRAM_GB"),
        "serving_engine": os.getenv("VALIDATE_SERVING_ENGINE"),
        "parallel_slots": os.getenv("VALIDATE_PARALLEL_SLOTS"),
        "inference_endpoint": os.getenv("VALIDATE_INFERENCE_ENDPOINT"),
    }
    resolved: dict[str, Any] = {}
    for key, val in env_map.items():
        if val is None or not str(val).strip():
            continue
        text = str(val).strip()
        if key in {"vram_gb", "parallel_slots"}:
            try:
                resolved[key] = int(text)
                continue
            except ValueError:
                pass
        resolved[key] = text
    return resolved or None


def write_run_meta(
    run_dir: Path | str,
    *,
    run_id: str,
    backend_ids: list[str],
    reference_date: str | None,
    backends: list[Any] | None = None,
    arm_metadata: dict[str, dict[str, Any]] | None = None,
    hardware_metadata: dict[str, Any] | None = None,
    prior_meta: dict[str, Any] | None = None,
    active_backend_ids: set[str] | None = None,
) -> Path:
    """Freeze configured labels/models and optional supplied arm metadata for reports.

    Model internals, prompts and retrieval settings stay unknown unless supplied.
    Resolved connection settings are captured separately under ``backends``.
    When resuming a multi-tier run with ``prior_meta``, frozen cards, backend
    entries, and per-arm hardware metadata for previously completed arms are
    preserved alongside newly executed arms.
    """
    resolved = {backend.id: backend for backend in backends or []}
    prior_cards = (prior_meta or {}).get("arm_cards") or {}
    prior_backends = (prior_meta or {}).get("backends") or {}
    supplied = arm_metadata or {}
    cards: dict[str, Any] = {}
    for bid in backend_ids:
        if (
            active_backend_ids is not None
            and bid not in active_backend_ids
            and bid not in supplied
            and isinstance(prior_cards.get(bid), dict)
        ):
            cards[bid] = dict(prior_cards[bid])
        else:
            cards[bid] = arm_card(
                bid, backend=resolved.get(bid), metadata=supplied.get(bid)
            )
    frozen_backends: dict[str, Any] = {}
    for bid in backend_ids:
        if (
            active_backend_ids is not None
            and bid not in active_backend_ids
            and isinstance(prior_backends.get(bid), dict)
        ):
            frozen_backends[bid] = dict(prior_backends[bid])
            continue
        backend = resolved.get(bid)
        if backend is not None:
            entry: dict[str, Any] = {
                "endpointUrl": backend.endpoint_url,
                "modelName": backend.model_name,
                "provider": backend.provider,
                "kind": backend.kind,
            }
            if backend.execution is not None:
                entry["execution"] = dict(backend.execution)
            frozen_backends[bid] = entry
        elif isinstance(prior_backends.get(bid), dict):
            frozen_backends[bid] = dict(prior_backends[bid])
    meta: dict[str, Any] = {
        "run_id": run_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "reference_date": (
            reference_date
            if reference_date is not None
            else (prior_meta or {}).get("reference_date")
        ),
        "backends": frozen_backends,
        "arm_cards": cards,
    }
    hw = resolve_hardware_metadata(hardware_metadata)
    prior_hw_by_arm = dict((prior_meta or {}).get("hardware_by_arm") or {})
    if hw:
        meta["hardware"] = hw
        target_arms = active_backend_ids if active_backend_ids is not None else set(backend_ids)
        for bid in backend_ids:
            if bid in target_arms:
                prior_hw_by_arm[bid] = dict(hw)
    elif isinstance((prior_meta or {}).get("hardware"), dict):
        meta["hardware"] = dict(prior_meta["hardware"])
    if prior_hw_by_arm:
        meta["hardware_by_arm"] = prior_hw_by_arm
    path = Path(run_dir) / "run_meta.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return path


def _row_is_good(row: dict[str, Any]) -> bool:
    """A turn counts as completed only if it answered: HTTP 200 with a non-empty,
    NON-FALLBACK answer. A status-200-but-empty row (upstream blip) or the hub's
    200-but-fallback envelope ("I could not produce a complete answer…") is NOT done —
    otherwise a fallback gets carried over on --resume instead of being re-run."""
    if (row.get("metrics") or {}).get("http_status") != 200:
        return False
    ans = ((row.get("response") or {}).get("answer") or "").strip()
    if not ans:
        return False
    if not any(ch.isalnum() for ch in ans):
        return False
    return "could not produce a complete answer" not in ans


def _load_prior_by_pair(
    resume_from: Path | str,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Load and rehydrate all prior rows grouped by ``(backend_id, scenario_id)``."""
    resume_dir = Path(resume_from)
    path = resume_dir / "results.jsonl"
    if not path.exists():
        return {}
    rows = read_jsonl(path, strict=False)
    ctx_cache: dict[str, dict[str, Any]] = {}
    by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        row = dict(r)
        if isinstance(row.get("response"), dict) and "context_ref" in row["response"]:
            row["response"] = rehydrate_response_envelope(
                resume_dir, row["response"], cache=ctx_cache
            )
        by_pair.setdefault((str(row.get("backend_id")), str(row.get("scenario_id"))), []).append(row)
    return by_pair


def _load_completed(
    resume_from: Path | str, expected_turns: dict[str, set[int]]
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Read a prior run dir and return {(backend_id, scenario_id): good_rows} for every
    scenario×backend whose *every* expected turn has a good row — those are carried over
    on resume. Anything partial/empty/missing is left out, so it gets re-run."""
    by_pair = _load_prior_by_pair(resume_from)
    completed: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for (bid, sid), rs in by_pair.items():
        want = expected_turns.get(sid)
        if not want:
            continue
        good = {r.get("turn"): r for r in rs if _row_is_good(r)}
        if want <= set(good):
            completed[(bid, sid)] = [good[n] for n in sorted(want)]
    return completed


@dataclass(frozen=True)
class CellPlanItem:
    """One deterministic unit of execution in ``execute_cell_matrix``."""

    cell_key: Any
    scenario_id: str
    backend_id: str
    turn: int = 1
    seed: int | None = None
    payload: Any = None


def _extract_http_status_from_error(exc: BaseException, default: int = 0) -> int:
    msg = str(exc)
    for pat in (
        r"\bfailed \[(\d{3})\]",
        r"\bHTTP\s+(\d{3})\b",
        r"\b(\d{3})\s+unavailable\b",
    ):
        m = re.search(pat, msg, flags=re.IGNORECASE)
        if m:
            code = int(m.group(1))
            if 100 <= code <= 599:
                return code
    return default


def execute_cell_matrix(
    items: list[CellPlanItem],
    *,
    run_dir: Path | str,
    output_dir: Path | str,
    execute_cell: Callable[[CellPlanItem], dict[str, Any]],
    completed_rows: dict[Any, dict[str, Any]] | None = None,
    on_resume_cell: Callable[[CellPlanItem, dict[str, Any]], dict[str, Any]] | None = None,
    on_error_cell: Callable[[CellPlanItem, Exception, int], dict[str, Any]] | None = None,
    isolate_errors: bool = True,
    events_path: Path | None = None,
    run_id: str | None = None,
) -> int:
    """Shared cell-execution spine across evaluation suites.

    Enforces fail-closed live dashboard startup (:8099), handles ``--resume``
    carry-over, streams flushed ``results.jsonl`` rows, emits standard
    ``evaluation`` events when ``events_path`` is given, and isolates per-cell
    failures when ``isolate_errors=True``.
    """
    from .live_dashboard import ensure_live_dashboard

    rdir = Path(run_dir)
    rdir.mkdir(parents=True, exist_ok=True)
    ensure_live_dashboard(run_dir=rdir, output_dir=Path(output_dir))

    results_path = rdir / "results.jsonl"
    written = 0
    with results_path.open("w", encoding="utf-8") as fh:
        for item in items:
            prior = completed_rows.get(item.cell_key) if completed_rows else None
            resumed = prior is not None
            if prior is not None:
                row = on_resume_cell(item, prior) if on_resume_cell is not None else dict(prior)
            else:
                try:
                    row = execute_cell(item)
                except Exception as exc:
                    if not isolate_errors:
                        raise
                    http_code = _extract_http_status_from_error(exc, default=0)
                    if on_error_cell is not None:
                        row = on_error_cell(item, exc, http_code)
                    else:
                        now = utc_now_iso()
                        row = {
                            **({"run_id": run_id} if run_id else {}),
                            "scenario_id": item.scenario_id,
                            "backend_id": item.backend_id,
                            "turn": item.turn,
                            "request": {"question": ""},
                            "response": None,
                            "metrics": compute_metrics(
                                envelope=None,
                                latency_ms=0,
                                http_status=http_code,
                                first_turn=(item.turn == 1),
                            ),
                            "error": f"{type(exc).__name__}: {exc}"[:500],
                            "started_at": now,
                            "ended_at": now,
                        }
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            fh.flush()
            written += 1

            if events_path is not None and item.scenario_id and item.backend_id:
                m = row.get("metrics") or {}
                ev: dict[str, Any] = {
                    "event_type": "evaluation",
                    "check": "chat_turn",
                    "run_id": run_id or row.get("run_id") or rdir.name,
                    "scenario_id": item.scenario_id,
                    "backend_id": item.backend_id,
                    "turn": row.get("turn") or item.turn,
                    "http_status": m.get("http_status"),
                    "latency_ms": m.get("latency_ms", 0),
                    "citation_count": m.get("citation_count", 0),
                }
                if resumed:
                    ev["resumed"] = True
                append_event(events_path, ev)
    return written


class _Client(Protocol):
    def new_session(self, patient: str) -> str: ...
    def chat(
        self,
        patient: str,
        session: str | None,
        question: str,
        *,
        profile: str | None = None,
        request_id: str | None = None,
    ) -> ChatResult: ...


@dataclass
class RunResult:
    run_id: str
    run_dir: Path
    manifest_path: Path
    results_path: Path
    report_path: Path
    result_count: int


def _provider_name(backends: list[Any]) -> str:
    providers: set[str] = set()
    for backend in backends:
        endpoint = str(getattr(backend, "endpoint_url", "") or "").lower()
        if "med-agent-hub" in endpoint or ":8080/" in endpoint:
            providers.add("med-agent-hub")
        elif ":8077/" in endpoint:
            providers.add("llama.cpp")
        else:
            providers.add("openai-compatible")
    if len(providers) == 1:
        return next(iter(providers))
    return "mixed" if providers else "unknown"


def _ordered_unique_strs(items: list[str]) -> list[str]:
    return list(dict.fromkeys(s for s in items if s))


def _merge_target_provenance(
    prior: list[dict[str, Any]] | None, current: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in [*(prior or []), *(current or [])]:
        if not isinstance(item, dict):
            continue
        key = json.dumps(item, sort_keys=True)
        if key not in seen:
            seen.add(key)
            merged.append(dict(item))
    return copy_target_provenance(merged)


def run_comparison(
    *,
    comparison_set_id: str,
    client: _Client,
    data_root: Path | str = "datasets/validation",
    output_dir: Path | str = "artifacts/validate",
    git_sha: str | None = None,
    target_provenance: list[dict[str, Any]] | None = None,
    arm_metadata: dict[str, dict[str, Any]] | None = None,
    corpus_provenance: dict[str, Any] | None = None,
    trace_file: Path | str | None = None,
    dataset_id: str = "large-demo-data-2-7-0",
    dataset_version: str = "2.7.0",
    schema_mapping_version: str = "openmrs-2.7-to-2.8@v0",
    gen_ai_provider_name: str | None = None,
    resume_from: Path | str | None = None,
    reference_date: str | None = None,
    backend_ids: list[str] | None = None,
    scenario_ids: list[str] | None = None,
    in_place: bool = False,
    run_dir: Path | str | None = None,
    hardware_metadata: dict[str, Any] | None = None,
) -> RunResult:
    # An explicit "now" for temporal scoring. Unset -> None, so every recorded row's
    # reference_date is absent and downstream falls back to the data era (today's
    # behavior). When set (either per-scenario or run-wide) it is recorded on every
    # result row, and passed to the client's chat() ONLY if that client accepts a
    # reference_date kwarg — the stock ChartSearchAiClient does not, so plumbing
    # degrades gracefully to record-only.
    data_root = Path(data_root)
    try:
        client_chat_parameters = inspect.signature(client.chat).parameters
        client_takes_ref_date = "reference_date" in client_chat_parameters
        client_takes_request_id = "request_id" in client_chat_parameters
        client_takes_provider = "provider" in client_chat_parameters
        client_takes_endpoint_url = "endpoint_url" in client_chat_parameters
        client_takes_execution = "execution" in client_chat_parameters
    except (ValueError, TypeError):
        # Best-effort capability probe — a non-introspectable client.chat (C-extension,
        # odd __call__) must NOT abort the run; degrade to record-only.
        client_takes_ref_date = False
        client_takes_request_id = False
        client_takes_provider = False
        client_takes_endpoint_url = False
        client_takes_execution = False
    try:
        session_takes_provider = "provider" in inspect.signature(client.new_session).parameters
    except (ValueError, TypeError):
        session_takes_provider = False
    cset = load_comparison_set(data_root / "comparison_sets" / f"{comparison_set_id}.json")
    active_scenario_ids = (
        _ordered_unique_strs(list(scenario_ids))
        if scenario_ids is not None
        else list(cset.scenario_ids)
    )
    active_scenario_set = set(active_scenario_ids)
    all_scenario_ids = _ordered_unique_strs([*cset.scenario_ids, *active_scenario_ids])
    scenarios_by_id = {
        sid: load_scenario(data_root / "scenarios" / f"{sid}.json")
        for sid in all_scenario_ids
    }

    active_backend_ids = (
        _ordered_unique_strs(list(backend_ids))
        if backend_ids is not None
        else list(cset.backend_ids)
    )
    active_backend_set = set(active_backend_ids)
    active_backends = resolve_backends(active_backend_ids, data_root / "backends.json")

    # Provider arms are routing REQUIREMENTS, not preferences: a client that cannot
    # pin the provider would silently run every arm on the server default — refuse
    # before any artifact is created (no silent fallback).
    provider_arms = [b.id for b in active_backends if b.provider]
    if provider_arms and not (client_takes_provider and session_takes_provider):
        raise ValueError(
            f"backend(s) {', '.join(provider_arms)} pin a provider but the client "
            "cannot route providers (chat/new_session lack a provider kwarg)"
        )

    # Read all prior state BEFORE creating/mutating the target run directory so
    # `--resume <dir> --in-place` (or `--run-dir <dir>`) safely reads before writing.
    effective_resume: Path | None = Path(resume_from) if resume_from else None
    if effective_resume is None and run_dir is not None and (Path(run_dir) / "results.jsonl").is_file():
        effective_resume = Path(run_dir)

    expected_turns_all = {
        sid: {t.n for t in sc.turns} for sid, sc in scenarios_by_id.items()
    }
    prior_manifest: dict[str, Any] = {}
    prior_meta: dict[str, Any] = {}
    prior_traces: list[dict[str, Any]] = []
    prior_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    completed: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if effective_resume is not None:
        if (effective_resume / "run_manifest.json").is_file():
            try:
                prior_manifest = json.loads(
                    (effective_resume / "run_manifest.json").read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                prior_manifest = {}
        prior_meta = load_run_meta(effective_resume)
        prior_traces = load_traces(effective_resume / "trace.jsonl")
        prior_by_pair = _load_prior_by_pair(effective_resume)
        completed = _load_completed(effective_resume, expected_turns_all)

    prior_backend_ids = _ordered_unique_strs(
        [
            *[bid for (bid, _sid) in prior_by_pair.keys()],
            *list((prior_meta.get("backends") or {}).keys()),
        ]
    )
    prior_scenario_ids = _ordered_unique_strs(
        [sid for (_bid, sid) in prior_by_pair.keys() if sid in scenarios_by_id]
    )
    included_scenario_ids = (
        [sid for sid in all_scenario_ids if sid in active_scenario_set or sid in set(prior_scenario_ids)]
        if scenario_ids is not None
        else list(cset.scenario_ids)
    )
    scenarios = [scenarios_by_id[sid] for sid in included_scenario_ids]

    prior_backend_set = set(prior_backend_ids)
    included_backend_ids = _ordered_unique_strs(
        [
            *[b for b in cset.backend_ids if b in active_backend_set or b in prior_backend_set],
            *[b for b in prior_backend_ids if b not in cset.backend_ids],
            *[b for b in active_backend_ids if b not in cset.backend_ids],
        ]
    )
    registry = load_backends(data_root / "backends.json")
    prior_backends_meta = prior_meta.get("backends") or {}
    prior_cards_meta = prior_meta.get("arm_cards") or {}
    backends: list[Backend] = []
    for bid in included_backend_ids:
        if bid in registry:
            backends.append(registry[bid])
        elif isinstance(prior_backends_meta.get(bid), dict):
            pb = prior_backends_meta[bid]
            pc = prior_cards_meta.get(bid) or {}
            backends.append(
                Backend(
                    id=bid,
                    label=str(pc.get("label") or pc.get("title") or bid),
                    endpoint_url=str(pb.get("endpointUrl") or ""),
                    model_name=str(pb.get("modelName") or ""),
                    kind=str(pb.get("kind") or ""),
                    provider=str(pb.get("provider") or ""),
                    execution=dict(pb["execution"]) if isinstance(pb.get("execution"), dict) else None,
                )
            )
        else:
            raise ValueError(f"backend id {bid!r} not found in {data_root / 'backends.json'}")

    dataset_provenance = build_dataset_provenance(
        data_root, comparison_set_id, corpus_provenance=corpus_provenance
    )

    # Capture a rich patient profile (demographics + clinical snapshot) for each unique
    # patient the run touches, so the report grounds the comparison in the real chart.
    # Best-effort + optional: only if the client exposes get_patient_profile; never fatal.
    patients: dict[str, Any] = dict(prior_manifest.get("patients") or {})
    get_profile = getattr(client, "get_patient_profile", None)
    if get_profile is not None:
        for patient_uuid in dict.fromkeys(s.patient_ref for s in scenarios):
            if patient_uuid in patients and patients[patient_uuid]:
                continue
            try:
                profile = get_profile(patient_uuid)
                if profile:
                    patients[patient_uuid] = profile
            except Exception:
                pass

    if run_dir is not None:
        target_run_dir = Path(run_dir)
        same_as_resume = (
            effective_resume is not None
            and target_run_dir.resolve() == effective_resume.resolve()
        )
        run_id = str(
            (prior_manifest.get("run_id") if same_as_resume else None)
            or target_run_dir.name
        )
    elif in_place and effective_resume is not None:
        target_run_dir = effective_resume
        run_id = str(prior_manifest.get("run_id") or target_run_dir.name)
    else:
        run_id = str(uuid4())
        target_run_dir = Path(output_dir) / run_id

    merged_provenance = _merge_target_provenance(
        prior_manifest.get("target_provenance"), target_provenance
    )
    manifest = RunManifest(
        run_id=run_id,
        project="clinical-ai-validation-harness",
        component="validate",
        git_sha=git_sha or prior_manifest.get("git_sha"),
        target_provenance=merged_provenance,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        schema_mapping_version=schema_mapping_version,
        gen_ai_provider_name=gen_ai_provider_name or _provider_name(backends),
        patients=patients,
        dataset_provenance=dataset_provenance,
    )
    manifest_path = target_run_dir / "run_manifest.json"
    events_path = target_run_dir / "events.jsonl"
    results_path = target_run_dir / "results.jsonl"
    target_run_dir.mkdir(parents=True, exist_ok=True)
    # When updating an existing run_dir in place, reset events.jsonl and results.jsonl
    # after loading prior rows into memory so unified rows are written cleanly once.
    if effective_resume is not None and target_run_dir.resolve() == effective_resume.resolve():
        events_path.unlink(missing_ok=True)
        results_path.unlink(missing_ok=True)

    write_manifest(manifest_path, manifest)
    freeze_inputs(
        data_root,
        target_run_dir,
        comparison_set_id,
        scenario_ids=[s.id for s in scenarios],
    )
    write_run_meta(
        target_run_dir,
        run_id=run_id,
        backend_ids=[b.id for b in backends],
        reference_date=reference_date,
        backends=backends,
        arm_metadata=arm_metadata,
        hardware_metadata=hardware_metadata,
        prior_meta=prior_meta if effective_resume is not None else None,
        active_backend_ids=active_backend_set if effective_resume is not None else None,
    )
    append_event(
        events_path,
        {
            "event_type": "run",
            "run_id": run_id,
            "component": "validate",
            "comparison_set": comparison_set_id,
            "transport": cset.transport,
            "scenario_ids": [s.id for s in scenarios],
            "backend_ids": [b.id for b in backends],
            "active_backend_ids": active_backend_ids,
            "reference_date": reference_date,
        },
    )

    from .live_dashboard import ensure_live_dashboard

    ensure_live_dashboard(run_dir=target_run_dir, output_dir=Path(output_dir))

    repo = JsonlRepository(authored_root=data_root, run_dir=target_run_dir)
    result_count = 0

    # Backends run sequentially because a chat session is per (patient, user) and
    # opening a new one closes the prior — NOT because of any global backend state.
    # The backend is selected per /chat request (a per-request override), so a run
    # never mutates chartsearchai's config-controlled global default.
    for backend in backends:
        backend_is_active = backend.id in active_backend_set
        append_event(
            events_path,
            {
                "event_type": "backend_selected",
                "run_id": run_id,
                "backend_id": backend.id,
                "label": backend.label,
                "endpointUrl": backend.endpoint_url,
                "modelName": backend.model_name,
                "transport": cset.transport,
                **({"execution": dict(backend.execution)} if backend.execution is not None else {}),
            },
        )
        for scenario in scenarios:
            pair = (backend.id, scenario.id)
            effective_ref_date = scenario.reference_date if scenario.reference_date is not None else reference_date
            scenario_is_active = scenario.id in active_scenario_set

            # Unselected arms/scenarios in a multi-tier `--backends` / `--scenarios` pass
            # NEVER invoke the live client (which points at a different tier's hardware);
            # carry over their prior recorded rows verbatim if present.
            if not backend_is_active or not scenario_is_active:
                carried_rows = completed.get(pair) or prior_by_pair.get(pair) or []
                for prior in carried_rows:
                    preserved_ref = prior.get("reference_date")
                    row = {
                        **prior,
                        "run_id": run_id,
                        "reference_date": (
                            preserved_ref if preserved_ref is not None else effective_ref_date
                        ),
                    }
                    repo.save("results", row)
                    m = row.get("metrics") or {}
                    append_event(events_path, {
                        "event_type": "evaluation", "check": "chat_turn", "run_id": run_id,
                        "scenario_id": scenario.id, "backend_id": backend.id,
                        "turn": row.get("turn"), "http_status": m.get("http_status"),
                        "latency_ms": m.get("latency_ms"),
                        "citation_count": m.get("citation_count", 0), "resumed": True,
                    })
                    result_count += 1
                continue

            if pair in completed:
                # Carry over the prior good rows, re-stamped with this run_id. Preserve an
                # existing row-level reference_date when resuming across cohorts unless an
                # explicit override was passed without a prior date.
                for prior in completed[pair]:
                    preserved_ref = prior.get("reference_date")
                    row = {
                        **prior,
                        "run_id": run_id,
                        "reference_date": (
                            effective_ref_date
                            if effective_ref_date is not None
                            else preserved_ref
                        ),
                    }
                    repo.save("results", row)
                    m = row.get("metrics") or {}
                    append_event(events_path, {
                        "event_type": "evaluation", "check": "chat_turn", "run_id": run_id,
                        "scenario_id": scenario.id, "backend_id": backend.id,
                        "turn": row.get("turn"), "http_status": m.get("http_status"),
                        "latency_ms": m.get("latency_ms"),
                        "citation_count": m.get("citation_count", 0), "resumed": True,
                    })
                    result_count += 1
                continue
            try:
                if backend.provider and session_takes_provider:
                    session = client.new_session(
                        scenario.patient_ref, provider=backend.provider
                    )
                else:
                    session = client.new_session(scenario.patient_ref)
            except Exception as exc:
                # Couldn't open a session (e.g. backend restarting) even after the
                # client's retries: record each turn as an error and move on — never
                # abort the whole run because one scenario couldn't start.
                for turn in scenario.turns:
                    now = utc_now_iso()
                    metrics = compute_metrics(
                        envelope=None, latency_ms=0, http_status=0, first_turn=(turn.n == 1))
                    repo.save("results", {
                        "run_id": run_id, "scenario_id": scenario.id, "backend_id": backend.id,
                        "turn": turn.n,
                        "request": {"patient": scenario.patient_ref, "session": None,
                                    "question": turn.question},
                        "response": None, "metrics": metrics,
                        "error": f"new_session failed: {type(exc).__name__}: {exc}"[:500],
                        "started_at": now, "ended_at": now,
                        "reference_date": effective_ref_date,
                    })
                    result_count += 1
                continue
            first_turn = True
            for turn in scenario.turns:
                session_sent = session
                request_id = str(uuid4()) if client_takes_request_id else None
                started = utc_now_iso()
                # The bundled provider has no product profiles — its modelName is
                # informative (run_meta), never sent as a profile.
                chat_kwargs: dict[str, Any] = (
                    {} if backend.provider == "bundled" else {"profile": backend.model_name}
                )
                if backend.provider:
                    chat_kwargs["provider"] = backend.provider
                if client_takes_ref_date:
                    chat_kwargs["reference_date"] = effective_ref_date
                if client_takes_request_id:
                    chat_kwargs["request_id"] = request_id
                if client_takes_endpoint_url and backend.endpoint_url:
                    chat_kwargs["endpoint_url"] = backend.endpoint_url
                if client_takes_execution and backend.execution is not None:
                    chat_kwargs["execution"] = dict(backend.execution)
                try:
                    res = client.chat(
                        scenario.patient_ref, session_sent, turn.question, **chat_kwargs,
                    )
                except Exception as exc:
                    # A hung/failed request must NOT abort the whole run — record it
                    # as an error result (like a non-200 response) and continue.
                    res = ChatResult(status=0, envelope=None, latency_ms=0,
                                     raw_text=f"request failed: {type(exc).__name__}: {exc}")
                ended = utc_now_iso()
                if res.envelope and res.envelope.get("session"):
                    session = res.envelope["session"]
                metrics = compute_metrics(
                    envelope=res.envelope,
                    latency_ms=res.latency_ms,
                    http_status=res.status,
                    first_turn=first_turn,
                )
                # Two-call architecture: fire a same-session In-Depth call on the FIRST turn, elaborating
                # that first answer (the session carries it as the prior assistant turn) — FORCED for every
                # scenario so the In-Depth is always present and testable. The In-Depth is a SIDE artifact:
                # its session is NOT propagated back (below), so it never contaminates later turns. Nested
                # with its own latency; a failure degrades to no in-depth (never fatal); arms with no
                # in-depth backend are unaffected.
                indepth_artifact = None
                is_first_turn = turn is scenario.turns[0]
                if (is_first_turn and backend.indepth_model and backend.indepth_endpoint
                        and res.status == 200 and res.envelope):
                    id_kwargs: dict[str, Any] = {"profile": backend.indepth_model}
                    indepth_request_id = (
                        str(uuid4()) if client_takes_request_id else None
                    )
                    if client_takes_request_id:
                        id_kwargs["request_id"] = indepth_request_id
                    if client_takes_endpoint_url and backend.indepth_endpoint:
                        id_kwargs["endpoint_url"] = backend.indepth_endpoint
                    indepth_session = session
                    indepth_started = utc_now_iso()
                    try:
                        ires = client.chat(
                            scenario.patient_ref, indepth_session,
                            "Now provide the in-depth clinical background for that answer.",
                            **id_kwargs,
                        )
                    except Exception as exc:
                        ires = ChatResult(status=0, envelope=None, latency_ms=0,
                                          raw_text=f"in-depth request failed: {type(exc).__name__}: {exc}")
                    indepth_ended = utc_now_iso()
                    # Do NOT propagate the In-Depth's session — it is an evaluation artifact, not part of
                    # the conversation; later turns continue from the answer's session (no contamination).
                    indepth_artifact = {
                        "response": ires.envelope,
                        "latency_ms": ires.latency_ms,
                        "http_status": ires.status,
                        "model_name": backend.indepth_model,
                        "session": indepth_session,
                        "started_at": indepth_started,
                        "ended_at": indepth_ended,
                        "error": None if ires.status == 200 else (ires.raw_text or "")[:500],
                        **(
                            {"request_id": indepth_request_id}
                            if indepth_request_id
                            else {}
                        ),
                    }
                row = {
                    "run_id": run_id,
                    "scenario_id": scenario.id,
                    "backend_id": backend.id,
                    "turn": turn.n,
                    "request": {
                        "patient": scenario.patient_ref,
                        "session": session_sent,
                        "question": turn.question,
                        "profile": chat_kwargs.get("profile"),
                        "provider": backend.provider or None,
                        **({"execution": dict(chat_kwargs["execution"])} if "execution" in chat_kwargs else {}),
                        **({"request_id": request_id} if request_id else {}),
                    },
                    "response": res.envelope,
                    "metrics": metrics,
                    "error": None if res.status == 200 else (res.raw_text or "")[:500],
                    "started_at": started,
                    "ended_at": ended,
                    "reference_date": effective_ref_date,
                }
                if indepth_artifact is not None:
                    row["indepth"] = indepth_artifact
                repo.save("results", row)
                append_event(
                    events_path,
                    {
                        "event_type": "evaluation",
                        "check": "chat_turn",
                        "run_id": run_id,
                        "scenario_id": scenario.id,
                        "backend_id": backend.id,
                        "turn": turn.n,
                        "http_status": res.status,
                        "latency_ms": res.latency_ms,
                        "citation_count": metrics["citation_count"],
                    },
                )
                result_count += 1
                first_turn = False

    candidates = list(prior_traces)
    if trace_file is not None:
        candidates.extend(load_traces(Path(trace_file)))
    capture_traces(target_run_dir, candidates)
    report_path = build_report(target_run_dir)

    return RunResult(
        run_id=run_id,
        run_dir=target_run_dir,
        manifest_path=manifest_path,
        results_path=results_path,
        report_path=report_path,
        result_count=result_count,
    )
