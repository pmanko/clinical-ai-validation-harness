"""Pluggable transport contracts and OpenAI-compatible client for `clinical-eval-core`."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Callable, Protocol, runtime_checkable
from uuid import uuid4

import requests

from .models import Backend, ComparisonSet

_DELTA_EVENTS = frozenset({"preliminary_delta", "reasoning_delta", "answer_delta"})


@dataclass
class ChatResult:
    status: int
    envelope: dict[str, Any] | None
    latency_ms: int
    raw_text: str = ""


@runtime_checkable
class EvalTransport(Protocol):
    """Minimal transport interface expected by `runner` and `concurrency`."""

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


TransportContractValidator = Callable[[ComparisonSet, list[Backend]], None]


@dataclass(frozen=True)
class TransportSpec:
    """Registration record binding a named transport to its client and contract check."""

    name: str
    factory: Callable[..., Any] | None = None
    validate_contract: TransportContractValidator | None = None
    default_accounts: tuple[tuple[str, str], ...] = ()


_TRANSPORT_REGISTRY: dict[str, TransportSpec] = {}


def register_transport(spec: TransportSpec) -> TransportSpec:
    """Register or override a transport specification by name."""
    _TRANSPORT_REGISTRY[spec.name] = spec
    return spec


def get_transport_spec(name: str) -> TransportSpec | None:
    """Look up a registered transport specification by name."""
    return _TRANSPORT_REGISTRY.get(name)


def create_transport(name: str, **kwargs: Any) -> Any:
    """Instantiate the client configured for a registered transport."""
    spec = _TRANSPORT_REGISTRY.get(name)
    if spec is None or spec.factory is None:
        raise ValueError(f"No transport client registered for {name!r}")
    return spec.factory(**kwargs)


def _percentile(sorted_values: list[float], pct: float) -> float | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return round(sorted_values[0], 2)
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    weight = rank - low
    return round(sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight, 2)


def _compute_stream_timings(
    event_timings: Sequence[tuple[str, float]],
    *,
    total_latency_ms: int | None = None,
    raw_delta_count: int = 0,
    raw_answer_delta_count: int = 0,
) -> dict[str, Any]:
    first_by_event: dict[str, float] = {}
    last_by_event: dict[str, float] = {}
    delta_times: list[float] = []
    answer_delta_times: list[float] = []
    for event_name, elapsed_ms in event_timings:
        first_by_event.setdefault(event_name, elapsed_ms)
        last_by_event[event_name] = elapsed_ms
        if event_name in _DELTA_EVENTS:
            delta_times.append(elapsed_ms)
        if event_name == "answer_delta":
            answer_delta_times.append(elapsed_ms)

    def _ms(val: float | None) -> int | None:
        return round(val) if val is not None else None

    preliminary_start = _ms(first_by_event.get("preliminary_delta"))
    reasoning_start = _ms(first_by_event.get("reasoning_delta"))
    answer_delta_start = _ms(first_by_event.get("answer_delta"))
    answer_done = _ms(first_by_event.get("answer_done"))
    answer_validation = _ms(last_by_event.get("answer_validation"))
    evidence_updated = _ms(last_by_event.get("evidence_updated"))
    indepth_done = _ms(
        last_by_event.get("indepth_done")
        if "indepth_done" in last_by_event
        else last_by_event.get("indepth_error")
    )
    turn_done = _ms(
        last_by_event.get("turn_done")
        if "turn_done" in last_by_event
        else last_by_event.get("turn_error")
    )
    if turn_done is None and total_latency_ms is not None:
        turn_done = total_latency_ms

    first_delta_candidates = [
        ts
        for ts in (
            first_by_event.get("preliminary_delta"),
            first_by_event.get("reasoning_delta"),
            first_by_event.get("answer_delta"),
        )
        if ts is not None
    ]
    ttft_ms = (
        round(min(first_delta_candidates))
        if first_delta_candidates
        else answer_done
    )

    token_times = answer_delta_times if len(answer_delta_times) >= 2 else delta_times
    if len(token_times) >= 2:
        intervals = sorted(
            max(0.0, token_times[i] - token_times[i - 1])
            for i in range(1, len(token_times))
        )
        itl_p50_ms = _percentile(intervals, 50.0)
        itl_p95_ms = _percentile(intervals, 95.0)
        tpot_ms = round(
            (token_times[-1] - token_times[0]) / (len(token_times) - 1), 2
        )
    else:
        itl_p50_ms = None
        itl_p95_ms = None
        tpot_ms = None

    return {
        "ttft_ms": ttft_ms,
        "preliminary_start_ms": preliminary_start,
        "reasoning_start_ms": reasoning_start,
        "answer_delta_start_ms": answer_delta_start,
        "answer_done_ms": answer_done,
        "answer_validation_ms": answer_validation,
        "evidence_updated_ms": evidence_updated,
        "indepth_done_ms": indepth_done,
        "turn_done_ms": turn_done,
        "delta_count": len(delta_times) if event_timings else raw_delta_count,
        "answer_delta_count": (
            len(answer_delta_times) if event_timings else raw_answer_delta_count
        ),
        "itl_p50_ms": itl_p50_ms,
        "itl_p95_ms": itl_p95_ms,
        "tpot_ms": tpot_ms,
    }


def collapse_turn_stream(
    raw: str,
    *,
    event_timings: Sequence[tuple[str, float]] | None = None,
    total_latency_ms: int | None = None,
) -> dict[str, Any]:
    """Collapse a named-event `/chat/stream` SSE body into the normalized answer envelope."""
    envelope: dict[str, Any] = {}
    indepth: dict[str, Any] | None = None
    events: list[str] = []
    raw_delta_count = 0
    raw_answer_delta_count = 0
    event = ""
    for line in raw.splitlines():
        if line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and event:
            data = line.split(":", 1)[1].strip()
            try:
                payload = json.loads(data) if data else {}
            except ValueError:
                payload = {}
            if event in _DELTA_EVENTS:
                raw_delta_count += 1
                if event == "answer_delta":
                    raw_answer_delta_count += 1
            elif not event.endswith("_delta"):
                events.append(event)
            if isinstance(payload, dict):
                if event == "answer_done" or (
                    "answer" in envelope
                    and "answer" in payload
                    and event not in ("turn_error", "error")
                ):
                    envelope.update(payload)
                elif event == "indepth_done":
                    indepth = payload
                elif event == "indepth_error":
                    indepth = (
                        payload
                        if "error" in payload
                        else {
                            "error": payload.get("message") or "in-depth failed",
                            **payload,
                        }
                    )
                elif event in ("turn_error", "error") and "answer" not in envelope:
                    envelope.update(payload)
            event = ""
    out = dict(envelope)
    if indepth is not None and "inDepth" not in out:
        out["inDepth"] = indepth
    out["events"] = events
    if event_timings is not None or total_latency_ms is not None:
        out["stream_timings"] = _compute_stream_timings(
            event_timings or (),
            total_latency_ms=total_latency_ms,
            raw_delta_count=raw_delta_count,
            raw_answer_delta_count=raw_answer_delta_count,
        )
    return out


def _coerce_openai_content_to_envelope(content: Any) -> dict[str, Any]:
    """Normalize OpenAI completion content into the standard evaluation envelope shape."""
    if isinstance(content, dict):
        envelope = dict(content)
        envelope.setdefault("answer", str(envelope.get("answer") or ""))
        envelope.setdefault("references", envelope.get("citations") or [])
        envelope.setdefault("blocks", [])
        return envelope
    if isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    parsed = dict(parsed)
                    parsed.setdefault("answer", str(parsed.get("answer") or ""))
                    parsed.setdefault("references", parsed.get("citations") or [])
                    parsed.setdefault("blocks", [])
                    return parsed
            except ValueError:
                pass
        return {
            "answer": content,
            "references": [],
            "blocks": [],
        }
    return {
        "answer": "" if content is None else str(content),
        "references": [],
        "blocks": [],
    }


class OpenAICompatibleClient:
    """General-purpose client for any OpenAI-compatible ``/v1/chat/completions`` endpoint."""

    _RETRYABLE = frozenset({429, 500, 502, 503, 504})

    def __init__(
        self,
        base_url: str | None = None,
        *,
        api_key: str | None = None,
        system_prompt: str | None = None,
        stream: bool | None = None,
        timeout: float = 2400.0,
        min_interval_s: float | None = None,
        max_retries: int | None = None,
        retry_wait_s: float | None = None,
        session: requests.Session | None = None,
        chart_client: Any | None = None,
    ) -> None:
        self.base_url = (
            base_url
            or os.environ.get("OPENAI_COMPATIBLE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "http://127.0.0.1:8080/v1/chat/completions"
        ).rstrip("/")
        self.system_prompt = system_prompt or os.environ.get("VALIDATE_SYSTEM_PROMPT")
        if stream is not None:
            self.stream = stream
        else:
            self.stream = os.environ.get("VALIDATE_OPENAI_STREAM", "").strip().lower() in {
                "1",
                "true",
                "yes",
            }
        self.timeout = timeout
        self.min_interval_s = (
            min_interval_s
            if min_interval_s is not None
            else float(os.environ.get("VALIDATE_MIN_INTERVAL_S", "0"))
        )
        self.max_retries = (
            max_retries
            if max_retries is not None
            else int(os.environ.get("VALIDATE_MAX_RETRIES", "3"))
        )
        self.retry_wait_s = (
            retry_wait_s
            if retry_wait_s is not None
            else float(os.environ.get("VALIDATE_RETRY_WAIT_S", "7.0"))
        )
        self._last_call = 0.0
        self._session = session or requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})
        resolved_key = (
            api_key
            or os.environ.get("VALIDATE_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
        )
        if resolved_key:
            self._session.headers.update({"Authorization": f"Bearer {resolved_key}"})
        self._conversations: dict[str, dict[str, Any]] = {}
        self._chart_client = chart_client

    def new_session(self, patient: str) -> str:
        session = str(uuid4())
        initial_messages: list[dict[str, str]] = []
        if self.system_prompt:
            initial_messages.append({"role": "system", "content": self.system_prompt})
        self._conversations[session] = {"patient": patient, "messages": initial_messages}
        return session

    def _throttle(self) -> None:
        if self.min_interval_s > 0:
            wait = self.min_interval_s - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)

    def _consume_sse_stream(
        self, response: Any, started: float
    ) -> tuple[str, str | None, dict[str, Any] | None, dict[str, Any]]:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        delta_timestamps_ms: list[int] = []
        ttft_ms: int | None = None
        last_delta_ms: int | None = None
        model_name: str | None = None
        usage: dict[str, Any] | None = None

        if hasattr(response, "iter_lines"):
            try:
                lines_iter = response.iter_lines(chunk_size=1, decode_unicode=True)
            except TypeError:
                lines_iter = response.iter_lines(decode_unicode=True)
        else:
            lines_iter = str(getattr(response, "text", "") or "").splitlines()
        for raw_line in lines_iter:
            if not raw_line:
                continue
            line = (
                raw_line.decode("utf-8", errors="replace")
                if isinstance(raw_line, bytes)
                else str(raw_line)
            ).strip()
            if not line.startswith("data:"):
                continue
            payload_str = line[5:].strip()
            if payload_str == "[DONE]":
                break
            try:
                chunk = json.loads(payload_str)
            except ValueError:
                continue
            if not isinstance(chunk, dict):
                continue
            now_ms = int(round((time.monotonic() - started) * 1000))
            if chunk.get("model") and not model_name:
                model_name = str(chunk["model"])
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
            choices = chunk.get("choices") or []
            delta = (
                choices[0].get("delta")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict)
                else None
            )
            if not isinstance(delta, dict):
                continue
            c_piece = delta.get("content")
            r_piece = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(r_piece, str) and r_piece:
                reasoning_parts.append(r_piece)
                if ttft_ms is None:
                    ttft_ms = now_ms
            if isinstance(c_piece, str) and c_piece:
                content_parts.append(c_piece)
                if ttft_ms is None:
                    ttft_ms = now_ms
                delta_timestamps_ms.append(now_ms)
                last_delta_ms = now_ms

        turn_done_ms = int(round((time.monotonic() - started) * 1000))
        answer_done_ms = last_delta_ms if last_delta_ms is not None else turn_done_ms
        if ttft_ms is None:
            ttft_ms = answer_done_ms

        itl_deltas = [
            float(b - a)
            for a, b in zip(delta_timestamps_ms, delta_timestamps_ms[1:])
            if b >= a
        ]
        stream_timings: dict[str, Any] = {
            "ttft_ms": ttft_ms,
            "answer_done_ms": answer_done_ms,
            "turn_done_ms": turn_done_ms,
            "answer_delta_count": len(delta_timestamps_ms),
            "itl_p50_ms": _percentile(itl_deltas, 0.50),
            "itl_p95_ms": _percentile(itl_deltas, 0.95),
            "tpot_ms": (
                round(
                    (delta_timestamps_ms[-1] - delta_timestamps_ms[0])
                    / (len(delta_timestamps_ms) - 1),
                    2,
                )
                if len(delta_timestamps_ms) >= 2
                and delta_timestamps_ms[-1] >= delta_timestamps_ms[0]
                else None
            ),
        }
        if reasoning_parts:
            stream_timings["reasoning_chars"] = sum(len(p) for p in reasoning_parts)
        return "".join(content_parts), model_name, usage, stream_timings

    def chat(
        self,
        patient: str,
        session: str | None,
        question: str,
        *,
        profile: str | None = None,
        endpoint_url: str | None = None,
        request_id: str | None = None,
    ) -> ChatResult:
        if not profile:
            raise ValueError("OpenAI-compatible comparisons require an explicit model profile")
        if not session:
            session = self.new_session(patient)
        conversation = self._conversations.setdefault(
            session, {"patient": patient, "messages": []}
        )
        if conversation["patient"] != patient:
            raise ValueError("session cannot be reused for a different patient/context")

        target_url = (endpoint_url or self.base_url).rstrip("/")
        messages = [*conversation["messages"], {"role": "user", "content": question}]
        body: dict[str, Any] = {
            "model": profile,
            "stream": self.stream,
            "messages": messages,
        }
        if request_id:
            body["user"] = request_id

        attempt = 0
        started = time.monotonic()
        while True:
            self._throttle()
            try:
                if self.stream:
                    try:
                        response = self._session.post(
                            target_url, json=body, timeout=self.timeout, stream=True
                        )
                    except TypeError:
                        response = self._session.post(
                            target_url, json=body, timeout=self.timeout
                        )
                else:
                    response = self._session.post(
                        target_url, json=body, timeout=self.timeout
                    )
            except requests.RequestException:
                self._last_call = time.monotonic()
                if attempt < self.max_retries:
                    attempt += 1
                    time.sleep(self.retry_wait_s)
                    continue
                raise
            self._last_call = time.monotonic()
            if response.status_code in self._RETRYABLE and attempt < self.max_retries:
                attempt += 1
                time.sleep(self.retry_wait_s)
                continue
            if response.status_code != 200:
                latency_ms = int((time.monotonic() - started) * 1000)
                return ChatResult(
                    status=response.status_code,
                    envelope=None,
                    latency_ms=latency_ms,
                    raw_text=getattr(response, "text", ""),
                )

            if self.stream:
                content_str, model_name, usage, stream_timings = self._consume_sse_stream(
                    response, started
                )
                latency_ms = int(stream_timings["turn_done_ms"])
                envelope = _coerce_openai_content_to_envelope(content_str)
                envelope["session"] = session
                envelope["model"] = model_name or profile
                if usage:
                    envelope["usage"] = usage
                envelope["stream_timings"] = stream_timings
                conversation["messages"] = [
                    *messages,
                    {"role": "assistant", "content": str(envelope.get("answer") or "")},
                ]
                return ChatResult(
                    status=200,
                    envelope=envelope,
                    latency_ms=latency_ms,
                    raw_text=content_str,
                )

            latency_ms = int((time.monotonic() - started) * 1000)
            try:
                completion = response.json()
                content = completion["choices"][0]["message"]["content"]
                envelope = _coerce_openai_content_to_envelope(content)
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                return ChatResult(
                    status=502,
                    envelope=None,
                    latency_ms=latency_ms,
                    raw_text=f"invalid openai completion: {exc}: {response.text[:500]}",
                )

            envelope["session"] = session
            envelope["model"] = str(completion.get("model") or profile)
            if isinstance(completion.get("usage"), dict) and "usage" not in envelope:
                envelope["usage"] = completion["usage"]
            if isinstance(completion.get("timings"), dict) and "timings" not in envelope:
                envelope["timings"] = completion["timings"]
            if isinstance(completion.get("x_medlog"), dict) and "x_medlog" not in envelope:
                envelope["x_medlog"] = dict(completion["x_medlog"])
            conversation["messages"] = [
                *messages,
                {"role": "assistant", "content": str(envelope.get("answer") or "")},
            ]
            return ChatResult(
                status=200,
                envelope=envelope,
                latency_ms=latency_ms,
                raw_text=response.text,
            )

    def get_patient_profile(self, patient: str) -> dict[str, Any]:
        if self._chart_client is None:
            return {}
        return self._chart_client.get_patient_profile(patient)


def _validate_hub_or_openai_contract(comparison: ComparisonSet, backends: list[Backend]) -> None:
    pinned = [backend.id for backend in backends if backend.provider]
    if pinned:
        names = ", ".join(pinned)
        raise ValueError(
            f"{comparison.transport} transport cannot route a pinned provider (no provider "
            f"kwarg on client.chat); use transport=chartsearchai for "
            f"provider_arm backends: {names}"
        )
    if comparison.transport == "openai-compatible":
        with_exec = [backend.id for backend in backends if backend.execution is not None]
        if with_exec:
            names = ", ".join(with_exec)
            raise ValueError(
                "openai-compatible transport does not accept hub execution specs; "
                f"use transport=med-agent-hub: {names}"
            )


def _validate_chartsearchai_contract(comparison: ComparisonSet, backends: list[Backend]) -> None:
    with_exec = [backend.id for backend in backends if backend.execution is not None]
    if with_exec:
        names = ", ".join(with_exec)
        raise ValueError(
            "ChartSearchAI comparisons send OpenMRS preset ids and do not accept raw hub "
            f"execution specs; use transport=med-agent-hub for low-level experiments: {names}"
        )

    invalid = [
        backend.id
        for backend in backends
        if backend.kind not in ("product_profile", "provider_arm")
    ]
    if invalid:
        names = ", ".join(invalid)
        raise ValueError(
            "ChartSearchAI comparisons accept kind=product_profile or kind=provider_arm "
            f"arms only; use transport=med-agent-hub for low-level experiments: {names}"
        )
    unrouted = [
        backend.id
        for backend in backends
        if backend.kind == "provider_arm" and not backend.provider
    ]
    if unrouted:
        names = ", ".join(unrouted)
        raise ValueError(
            f"provider_arm backends must pin a provider (bundled|hub): {names}"
        )


register_transport(
    TransportSpec(
        name="openai-compatible",
        factory=OpenAICompatibleClient,
        validate_contract=_validate_hub_or_openai_contract,
    )
)
register_transport(
    TransportSpec(
        name="med-agent-hub",
        factory=None,
        validate_contract=_validate_hub_or_openai_contract,
    )
)
register_transport(
    TransportSpec(
        name="chartsearchai",
        factory=None,
        validate_contract=_validate_chartsearchai_contract,
    )
)
