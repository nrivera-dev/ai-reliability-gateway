"""Week 2 Gateway tests: Complexity Router, 429/503 Fallback, JSON Repair, Semantic Cache, and /ask."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from ai_gateway.api.main import create_app
from ai_gateway.config import Settings
from ai_gateway.gateway.llm_client import LLMResult
from ai_gateway.gateway.resilience import ResilientExecutor
from ai_gateway.gateway.router import ComplexityRouter, ModelTier
from ai_gateway.gateway.semantic_cache import SemanticCache
from ai_gateway.models import B2BStructuredAnswer


class FakeStatusError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class ScriptedLLMClient:
    """Deterministic fake LLM returning scripted exceptions or responses."""

    def __init__(self, script: list[LLMResult | Exception]) -> None:
        self._script = list(script)
        self.calls: list[tuple[str, str]] = []

    def generate(self, prompt: str, *, model: str) -> LLMResult:
        self.calls.append((model, prompt))
        if not self._script:
            return LLMResult(
                text=json.dumps(
                    {
                        "answer": "Precio unitario $184.000 COP.",
                        "citations": ["orden_compra_OC-2026-8841::chunk-002"],
                        "confidence": "high",
                        "abstained": False,
                    }
                ),
                model=model,
                input_tokens=400,
                output_tokens=60,
            )
        nxt = self._script.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def test_complexity_router_splits_simple_vs_complex_queries() -> None:
    router = ComplexityRouter(
        fast_model="gemini-3.5-flash-lite",
        strong_model="gemini-3.8-flash",
    )
    simple = router.route("Cual es el precio unitario de VALV-4402-INOX?")
    assert simple.tier == ModelTier.FAST
    assert simple.model == "gemini-3.5-flash-lite"

    complex_q = router.route(
        "Calcula la diferencia total y verifica la penalidad por retraso entre VALV-4402-INOX y CABLE-THHN-12AWG"
    )
    assert complex_q.tier == ModelTier.STRONG
    assert complex_q.model == "gemini-3.8-flash"
    assert complex_q.complexity_score >= 4


def test_resilient_executor_retries_429_and_recovers() -> None:
    client = ScriptedLLMClient(
        [
            FakeStatusError(429, "429 RESOURCE_EXHAUSTED"),
            FakeStatusError(429, "429 Rate limit exceeded"),
            LLMResult(
                text='```json\n{"answer":"Ok","citations":["c1"],"confidence":"high","abstained":false}\n```',
                model="gemini-3.5-flash-lite",
                input_tokens=200,
                output_tokens=40,
            ),
        ]
    )
    executor = ResilientExecutor(client, max_retries_per_model=2, base_delay_seconds=0.0)
    outcome = executor.generate_structured(
        "prompt",
        schema=B2BStructuredAnswer,
        models=["gemini-3.5-flash-lite", "gemini-3.8-flash"],
    )
    assert outcome.model_used == "gemini-3.5-flash-lite"
    assert outcome.fallback_used is False
    assert outcome.attempts == 3


def test_resilient_executor_falls_back_on_503_unavailable() -> None:
    client = ScriptedLLMClient(
        [
            FakeStatusError(503, "503 UNAVAILABLE: experiencing high demand"),
            FakeStatusError(503, "503 UNAVAILABLE: experiencing high demand"),
            FakeStatusError(503, "503 UNAVAILABLE: experiencing high demand"),
            LLMResult(
                text='{"answer":"Fallback limpio","citations":["c1"],"confidence":"medium","abstained":false}',
                model="gemini-3.5-flash-lite",
                input_tokens=300,
                output_tokens=50,
            ),
        ]
    )
    executor = ResilientExecutor(client, max_retries_per_model=2, base_delay_seconds=0.0)
    outcome = executor.generate_structured(
        "prompt",
        schema=B2BStructuredAnswer,
        models=["gemini-3.8-flash", "gemini-3.5-flash-lite"],
    )
    assert outcome.model_used == "gemini-3.5-flash-lite"
    assert outcome.fallback_used is True
    assert outcome.attempts == 4


def test_resilient_executor_repairs_broken_json_via_pydantic() -> None:
    client = ScriptedLLMClient(
        [
            # Missing required `answer` and invalid confidence enum
            LLMResult(
                text='{"citations":["c1"],"confidence":"super_high"}',
                model="gemini-3.5-flash-lite",
                input_tokens=250,
                output_tokens=30,
            ),
            # Repaired JSON on second call
            LLMResult(
                text='{"answer":"Reparado","citations":["c1"],"confidence":"high","abstained":false}',
                model="gemini-3.5-flash-lite",
                input_tokens=300,
                output_tokens=45,
            ),
        ]
    )
    executor = ResilientExecutor(client, max_retries_per_model=1, base_delay_seconds=0.0)
    outcome = executor.generate_structured(
        "prompt",
        schema=B2BStructuredAnswer,
        models=["gemini-3.5-flash-lite"],
    )
    assert outcome.repaired_json is True
    assert outcome.attempts == 2
    assert outcome.parsed.model_dump()["answer"] == "Reparado"


def test_semantic_cache_hits_on_near_paraphrase_and_tracks_savings(tmp_path: Path) -> None:
    cache = SemanticCache(db_path=tmp_path / "cache.db", threshold=0.80)
    cache.store(
        "Cual es el precio unitario de VALV-4402-INOX?",
        {"answer": "$184.000", "citations": ["c1"], "confidence": "high", "abstained": False},
        model_used="gemini-3.5-flash-lite",
        baseline_cost_usd=0.00042,
    )

    hit = cache.lookup("Precio unitario de VALV-4402-INOX")
    assert hit.hit is True
    assert hit.similarity >= 0.80
    assert hit.saved_usd == 0.00042

    stats = cache.stats()
    assert stats["entries"] == 1
    assert stats["total_hits"] == 1


def test_ask_endpoint_end_to_end_and_cache_hit(tmp_path: Path, sample_pdfs: tuple[Path, Path]) -> None:
    po_pdf, _ = sample_pdfs
    fake_llm = ScriptedLLMClient([])
    settings = Settings(
        sqlite_db_path=tmp_path / "ask_e2e.db",
        embedding_backend="local",
        semantic_cache_threshold=0.80,
        gemini_api_key="",
    )
    app = create_app(settings=settings, llm_client=fake_llm, retry_base_delay=0.0)
    client = TestClient(app)

    assert client.post("/ingest", json={"pdf_path": str(po_pdf)}).status_code == 200

    first = client.post("/ask", json={"query": "Cual es el precio unitario de VALV-4402-INOX?"})
    assert first.status_code == 200
    body1 = first.json()
    assert body1["cache_hit"] is False
    assert body1["routed_tier"] == "fast"
    assert body1["model_used"] == "gemini-3.5-flash-lite"
    assert len(fake_llm.calls) == 1

    second = client.post("/ask", json={"query": "Precio unitario de VALV-4402-INOX"})
    assert second.status_code == 200
    body2 = second.json()
    assert body2["cache_hit"] is True
    assert body2["estimated_cost_usd"] == 0.0
    assert body2["attempts"] == 0
    assert len(fake_llm.calls) == 1  # No extra LLM call spent!

    stats = client.get("/cache/stats").json()
    assert stats["total_hits"] == 1
