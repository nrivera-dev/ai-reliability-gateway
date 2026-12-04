"""Resilient LLM execution: exponential backoff retries, model fallback, and Pydantic JSON repair."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from ai_gateway.gateway.llm_client import LLMClient, LLMResult
from ai_gateway.gateway.pricing import estimate_cost_usd

T = TypeVar("T", bound=BaseModel)

FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
TRANSIENT_MARKERS = ("429", "503", "502", "504", "rate limit", "resource_exhausted", "unavailable", "timeout", "overloaded")


def is_transient_error(exc: Exception) -> bool:
    """Identify retryable rate-limit, overload, and transient network/timeout failures."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status_code in (429, 502, 503, 504):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in TRANSIENT_MARKERS)


def extract_json_candidate(raw_text: str) -> str:
    """Strip Markdown fences and surrounding prose to isolate a JSON object/array."""
    text = raw_text.strip()
    fence_match = FENCE_RE.search(text)
    if fence_match:
        text = fence_match.group(1).strip()

    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        return text[first_brace : last_brace + 1]
    return text


@dataclass(frozen=True)
class ResilientCallOutcome:
    """Complete execution result plus retry, fallback, repair, and cost telemetry."""

    parsed: BaseModel
    model_used: str
    fallback_used: bool
    repaired_json: bool
    attempts: int
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float


class ResilientExecutor:
    """Wraps any LLMClient with bounded retries, cross-model fallback, and schema repair."""

    def __init__(
        self,
        client: LLMClient,
        *,
        max_retries_per_model: int = 2,
        base_delay_seconds: float = 0.5,
    ) -> None:
        self.client = client
        self.max_retries_per_model = max_retries_per_model
        self.base_delay_seconds = base_delay_seconds

    def _call_with_retries(self, prompt: str, *, model: str) -> tuple[LLMResult, int]:
        last_exc: Exception | None = None
        for attempts in range(1, self.max_retries_per_model + 2):
            try:
                return self.client.generate(prompt, model=model), attempts
            except Exception as exc:
                last_exc = exc
                if not is_transient_error(exc) or attempts == self.max_retries_per_model + 1:
                    raise
                if self.base_delay_seconds > 0:
                    time.sleep(self.base_delay_seconds * (2 ** (attempts - 1)))
        assert last_exc is not None
        raise last_exc

    def generate_structured(
        self,
        prompt: str,
        *,
        schema: type[T],
        models: list[str],
    ) -> ResilientCallOutcome:
        """Execute across fallback `models`, validating and repairing output against `schema`."""
        if not models:
            raise ValueError("At least one target model must be provided.")

        total_attempts = 0
        total_in = 0
        total_out = 0
        last_error: Exception | None = None

        for idx, model in enumerate(models):
            try:
                res, used = self._call_with_retries(prompt, model=model)
                total_attempts += used
                total_in += res.input_tokens
                total_out += res.output_tokens
            except Exception as exc:  # noqa: BLE001 - SDK/network errors vary by provider; try fallback model
                last_error = exc
                total_attempts += 1 if not is_transient_error(exc) else (self.max_retries_per_model + 1)
                continue

            repaired = False
            try:
                candidate = extract_json_candidate(res.text)
                parsed = schema.model_validate_json(candidate)
                return ResilientCallOutcome(
                    parsed=parsed,
                    model_used=model,
                    fallback_used=idx > 0,
                    repaired_json=False,
                    attempts=total_attempts,
                    input_tokens=total_in,
                    output_tokens=total_out,
                    estimated_cost_usd=estimate_cost_usd(model, total_in, total_out),
                )
            except (ValidationError, json.JSONDecodeError, ValueError) as val_err:
                repaired = True
                repair_prompt = (
                    "Your previous output failed JSON schema validation.\n"
                    f"Validation error:\n{val_err}\n\n"
                    f"Original broken output:\n{res.text}\n\n"
                    f"Required JSON schema:\n{json.dumps(schema.model_json_schema(), ensure_ascii=True)}\n\n"
                    "Return ONLY a single valid JSON object matching the schema, with no markdown fences."
                )
                try:
                    repair_res, repair_used = self._call_with_retries(repair_prompt, model=model)
                    total_attempts += repair_used
                    total_in += repair_res.input_tokens
                    total_out += repair_res.output_tokens
                    repaired_candidate = extract_json_candidate(repair_res.text)
                    parsed = schema.model_validate_json(repaired_candidate)
                    return ResilientCallOutcome(
                        parsed=parsed,
                        model_used=model,
                        fallback_used=idx > 0,
                        repaired_json=repaired,
                        attempts=total_attempts,
                        input_tokens=total_in,
                        output_tokens=total_out,
                        estimated_cost_usd=estimate_cost_usd(model, total_in, total_out),
                    )
                except Exception as repair_exc:  # noqa: BLE001 - if repair call fails, fall back cleanly
                    last_error = repair_exc
                    continue

        raise RuntimeError(f"All models failed ({models}). Last error: {last_error}") from last_error
