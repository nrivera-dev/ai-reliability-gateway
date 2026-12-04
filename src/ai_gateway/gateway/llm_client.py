"""Provider-agnostic LLM client abstraction using `google-genai` (foundation for Week 2 Router)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class LLMResult:
    """Normalized LLM generation output with token telemetry."""

    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0


class LLMClient(Protocol):
    """Protocol enabling clean mocked tests in CI at $0 cost."""

    def generate(self, prompt: str, *, model: str) -> LLMResult:
        """Generate text from a model identifier."""


class GeminiClient:
    """Google GenAI SDK wrapper supporting `gemini-3.5-flash-lite` and `gemini-3.8-flash`."""

    def __init__(self, api_key: str, *, timeout_seconds: float = 15.0) -> None:
        from google import genai
        from google.genai import types

        # Disable SDK-hidden retries so Gateway ResilientExecutor owns retry/fallback telemetry.
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=max(1000, int(timeout_seconds * 1000)),
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    def generate(self, prompt: str, *, model: str) -> LLMResult:
        response = self._client.models.generate_content(model=model, contents=prompt)
        usage = getattr(response, "usage_metadata", None)
        return LLMResult(
            text=response.text or "",
            model=model,
            input_tokens=int(getattr(usage, "prompt_token_count", 0) or 0),
            output_tokens=int(getattr(usage, "candidates_token_count", 0) or 0),
        )
