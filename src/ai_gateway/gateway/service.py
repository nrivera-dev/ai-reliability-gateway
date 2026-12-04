"""End-to-end Gateway service orchestrating Retrieval, Semantic Cache, Routing, and Resilience."""

from __future__ import annotations

import json
import time

from ai_gateway.config import Settings
from ai_gateway.gateway.llm_client import GeminiClient, LLMClient
from ai_gateway.gateway.pricing import estimate_cost_usd
from ai_gateway.gateway.resilience import ResilientExecutor
from ai_gateway.gateway.router import ComplexityRouter, ModelTier
from ai_gateway.gateway.semantic_cache import SemanticCache
from ai_gateway.models import AskRequest, AskResponse, B2BStructuredAnswer, BlockType, RetrievalHit
from ai_gateway.observability.telemetry import TelemetryManager
from ai_gateway.retrieval.hybrid_store import HybridStore


def _build_grounded_prompt(query: str, hits: list[RetrievalHit]) -> str:
    context_sections: list[str] = []
    for hit in hits:
        c = hit.chunk
        context_sections.append(
            f"[{c.chunk_id} | {c.source_name} | pp.{c.page_start}-{c.page_end}]\n{c.text}"
        )
    context_block = "\n\n---\n\n".join(context_sections) if context_sections else "NO_CONTEXT_FOUND"
    schema_json = json.dumps(B2BStructuredAnswer.model_json_schema(), ensure_ascii=True)
    return (
        "You are a precise B2B operations assistant. Answer ONLY using the verified context below.\n"
        "If the context lacks enough facts to answer accurately, set abstained=true, confidence='low', "
        "and state clearly what data is missing instead of guessing.\n"
        "Cite exact chunk_ids (e.g. 'orden_compra_OC-2026-8841::chunk-002') in `citations`.\n\n"
        f"VERIFIED CONTEXT:\n{context_block}\n\n"
        f"USER QUESTION:\n{query}\n\n"
        f"Return ONLY valid JSON matching this schema:\n{schema_json}"
    )


class GatewayService:
    """Coordinated Week 2 Gateway: Hybrid RAG + Semantic Cache + Dynamic Router + Resilient Executor."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: HybridStore,
        llm_client: LLMClient | None = None,
        cache: SemanticCache | None = None,
        router: ComplexityRouter | None = None,
        telemetry: TelemetryManager | None = None,
        retry_base_delay: float = 0.4,
    ) -> None:
        self.settings = settings
        self.store = store
        self.cache = cache or SemanticCache(
            db_path=settings.sqlite_db_path,
            embedder=store.embedder,
            threshold=settings.semantic_cache_threshold,
        )
        self.router = router or ComplexityRouter(
            fast_model=settings.gemini_fast_model,
            strong_model=settings.gemini_strong_model,
        )
        self.telemetry = telemetry or TelemetryManager(
            db_path=settings.sqlite_db_path,
            release_version=settings.release_version,
            langfuse_public_key=settings.langfuse_public_key,
            langfuse_secret_key=settings.langfuse_secret_key,
            langfuse_host=settings.langfuse_host,
        )
        self._llm_client = llm_client
        self._retry_base_delay = retry_base_delay

    def _get_executor(self) -> ResilientExecutor:
        if self._llm_client is not None:
            client = self._llm_client
        else:
            if not self.settings.gemini_api_key or self.settings.gemini_api_key == "your_gemini_api_key_here":
                raise RuntimeError("GEMINI_API_KEY is not configured.")
            client = GeminiClient(
                api_key=self.settings.gemini_api_key,
                timeout_seconds=self.settings.request_timeout_seconds,
            )
        return ResilientExecutor(
            client,
            max_retries_per_model=2,
            base_delay_seconds=self._retry_base_delay,
        )

    def ask(self, payload: AskRequest) -> AskResponse:
        """Execute full semantic-cache -> retrieve -> route -> resilient-LLM flow."""
        t0 = time.perf_counter()

        # 1. Semantic Cache Check
        if payload.use_cache:
            cached = self.cache.lookup(payload.query)
            if cached.hit and cached.payload is not None:
                parsed = B2BStructuredAnswer.model_validate(cached.payload)
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                model_label = cached.original_model or "semantic-cache"
                self.telemetry.record_trace(
                    session_id="gateway",
                    operation="ask",
                    model_used=model_label,
                    cache_hit=True,
                    fallback_used=False,
                    final_state="ABSTAINED" if parsed.abstained else "COMPLETED",
                    latency_ms=elapsed_ms,
                    total_tokens=0,
                    estimated_cost_usd=0.0,
                    attributes={"routed_tier": "cache", "similarity": cached.similarity},
                )
                return AskResponse(
                    query=payload.query,
                    answer=parsed.answer,
                    citations=parsed.citations,
                    confidence=parsed.confidence,
                    abstained=parsed.abstained,
                    cache_hit=True,
                    cache_similarity=cached.similarity,
                    routed_tier="cache",
                    model_used=model_label,
                    fallback_used=False,
                    repaired_json=False,
                    attempts=0,
                    latency_ms=elapsed_ms,
                    input_tokens=0,
                    output_tokens=0,
                    estimated_cost_usd=0.0,
                    saved_usd=cached.saved_usd,
                    routing_reasons=[f"semantic_cache_hit:{cached.matched_query}"],
                    retrieved_chunks=[],
                )

        # 2. Hybrid Retrieval
        hits = self.store.search(payload.query, top_k=payload.top_k, mode="hybrid")
        context_chars = sum(len(h.chunk.text) for h in hits)
        table_chunks = sum(1 for h in hits if h.chunk.block_type == BlockType.TABLE)

        # 3. Dynamic Complexity Routing (no extra LLM latency)
        forced = ModelTier(payload.force_tier) if payload.force_tier else None
        decision = self.router.route(
            payload.query,
            context_chars=context_chars,
            table_chunks=table_chunks,
            force_tier=forced,
        )
        secondary_model = (
            self.settings.gemini_fast_model
            if decision.model == self.settings.gemini_strong_model
            else self.settings.gemini_strong_model
        )
        model_chain = [decision.model]
        if secondary_model != decision.model:
            model_chain.append(secondary_model)

        # 4. Resilient Execution + Pydantic Schema Repair
        prompt = _build_grounded_prompt(payload.query, hits)
        executor = self._get_executor()
        outcome = executor.generate_structured(
            prompt,
            schema=B2BStructuredAnswer,
            models=model_chain,
        )
        structured = B2BStructuredAnswer.model_validate(outcome.parsed)

        # Estimate what strong_model would have cost without smart routing/cache
        strong_baseline_cost = estimate_cost_usd(
            self.settings.gemini_strong_model,
            outcome.input_tokens,
            outcome.output_tokens,
        )
        saved_usd = max(0.0, round(strong_baseline_cost - outcome.estimated_cost_usd, 8))

        if payload.use_cache and not structured.abstained:
            self.cache.store(
                payload.query,
                structured.model_dump(),
                model_used=outcome.model_used,
                baseline_cost_usd=strong_baseline_cost,
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        self.telemetry.record_trace(
            session_id="gateway",
            operation="ask",
            model_used=outcome.model_used,
            cache_hit=False,
            fallback_used=outcome.fallback_used,
            final_state="ABSTAINED" if structured.abstained else "COMPLETED",
            latency_ms=elapsed_ms,
            total_tokens=outcome.input_tokens + outcome.output_tokens,
            estimated_cost_usd=outcome.estimated_cost_usd,
            attributes={"routed_tier": decision.tier.value, "repaired_json": outcome.repaired_json},
        )
        return AskResponse(
            query=payload.query,
            answer=structured.answer,
            citations=structured.citations,
            confidence=structured.confidence,
            abstained=structured.abstained,
            cache_hit=False,
            cache_similarity=0.0,
            routed_tier=decision.tier.value,
            model_used=outcome.model_used,
            fallback_used=outcome.fallback_used,
            repaired_json=outcome.repaired_json,
            attempts=outcome.attempts,
            latency_ms=elapsed_ms,
            input_tokens=outcome.input_tokens,
            output_tokens=outcome.output_tokens,
            estimated_cost_usd=outcome.estimated_cost_usd,
            saved_usd=saved_usd,
            routing_reasons=decision.reasons,
            retrieved_chunks=[h.chunk.chunk_id for h in hits],
        )
