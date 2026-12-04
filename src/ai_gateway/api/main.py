"""FastAPI service exposing ingestion, hybrid RRF retrieval, and Week 2 Gateway endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from ai_gateway.agent.state_machine import DeterministicB2BAgent
from ai_gateway.config import Settings, get_settings
from ai_gateway.gateway.llm_client import LLMClient
from ai_gateway.gateway.service import GatewayService
from ai_gateway.ingestion import chunk_blocks, parse_pdf_file
from ai_gateway.mcp_server.security import B2BMCPToolbox
from ai_gateway.models import (
    AgentRunRequest,
    AgentRunResponse,
    ApprovalDecisionRequest,
    ApprovalDecisionResponse,
    AskRequest,
    AskResponse,
    BlockType,
    IngestResponse,
    RetrieveRequest,
    RetrieveResponse,
)
from ai_gateway.observability.telemetry import TelemetryManager
from ai_gateway.retrieval.embeddings import build_embedder
from ai_gateway.retrieval.hybrid_store import HybridStore


class IngestPathRequest(BaseModel):
    """Ingest a local PDF file by path into the hybrid index."""

    pdf_path: str = Field(min_length=1)
    doc_id: str | None = None


def create_app(
    settings: Settings | None = None,
    *,
    llm_client: LLMClient | None = None,
    retry_base_delay: float = 0.4,
) -> FastAPI:
    """Create a configured FastAPI instance (supports clean dependency injection for tests)."""
    cfg = settings or get_settings()
    embedder = build_embedder(
        backend=cfg.embedding_backend,
        api_key=cfg.gemini_api_key,
        model=cfg.gemini_embedding_model,
    )
    store = HybridStore(db_path=cfg.sqlite_db_path, embedder=embedder)
    telemetry = TelemetryManager(
        db_path=cfg.sqlite_db_path,
        release_version=cfg.release_version,
        langfuse_public_key=cfg.langfuse_public_key,
        langfuse_secret_key=cfg.langfuse_secret_key,
        langfuse_host=cfg.langfuse_host,
    )
    gateway = GatewayService(
        settings=cfg,
        store=store,
        llm_client=llm_client,
        telemetry=telemetry,
        retry_base_delay=retry_base_delay,
    )
    toolbox = B2BMCPToolbox(
        db_path=cfg.sqlite_db_path,
        auth_token=cfg.mcp_auth_token,
        rate_limit_per_minute=cfg.mcp_rate_limit_per_minute,
    )
    agent = DeterministicB2BAgent(
        settings=cfg,
        store=store,
        toolbox=toolbox,
        llm_client=llm_client,
        retry_base_delay=retry_base_delay,
    )

    application = FastAPI(
        title="AI Reliability Gateway",
        version="0.4.0",
        description="Table-aware Hybrid RAG, Semantic Gateway, Deterministic Agent, Private MCP & CI Eval Gate",
    )
    application.state.settings = cfg
    application.state.store = store
    application.state.telemetry = telemetry
    application.state.gateway = gateway
    application.state.toolbox = toolbox
    application.state.agent = agent

    @application.get("/health")
    def health() -> dict[str, object]:
        return {
            "status": "ok",
            "indexed_chunks": application.state.store.chunk_count,
            "embedding_backend": cfg.embedding_backend,
            "fast_model": cfg.gemini_fast_model,
            "strong_model": cfg.gemini_strong_model,
            "cache_stats": application.state.gateway.cache.stats(),
        }

    @application.post("/ingest", response_model=IngestResponse)
    def ingest_pdf(payload: IngestPathRequest) -> IngestResponse:
        path = Path(payload.pdf_path)
        if not path.exists() or path.suffix.lower() != ".pdf":
            raise HTTPException(status_code=404, detail=f"PDF not found: {path}")

        blocks, pages_parsed = parse_pdf_file(path)
        doc_id = payload.doc_id or path.stem
        chunks = chunk_blocks(
            blocks,
            doc_id=doc_id,
            source_name=path.name,
            max_chars=cfg.chunk_max_chars,
            overlap_chars=cfg.chunk_overlap_chars,
        )
        indexed = application.state.store.upsert_chunks(chunks)
        tables_detected = sum(1 for b in blocks if b.block_type == BlockType.TABLE)
        return IngestResponse(
            doc_id=doc_id,
            source_name=path.name,
            pages_parsed=pages_parsed,
            blocks_extracted=len(blocks),
            tables_detected=tables_detected,
            chunks_indexed=indexed,
        )

    @application.post("/retrieve", response_model=RetrieveResponse)
    def retrieve(payload: RetrieveRequest) -> RetrieveResponse:
        hits = application.state.store.search(
            payload.query,
            top_k=payload.top_k,
            mode=payload.mode,
        )
        return RetrieveResponse(query=payload.query, mode=payload.mode, hits=hits)

    @application.post("/ask", response_model=AskResponse)
    def ask(payload: AskRequest) -> AskResponse:
        try:
            return application.state.gateway.ask(payload)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @application.get("/cache/stats")
    def cache_stats() -> dict[str, object]:
        return application.state.gateway.cache.stats()

    @application.get("/metrics/telemetry")
    def telemetry_metrics() -> dict[str, object]:
        return application.state.telemetry.summary()

    @application.post("/agent/run", response_model=AgentRunResponse)
    def run_agent(payload: AgentRunRequest) -> AgentRunResponse:
        try:
            return application.state.agent.run(payload)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @application.post("/agent/approve", response_model=ApprovalDecisionResponse)
    def approve_action(payload: ApprovalDecisionRequest) -> ApprovalDecisionResponse:
        try:
            return application.state.toolbox.record_human_decision(
                approval_id=payload.approval_id,
                approved=payload.approved,
                reviewer=payload.reviewer,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return application


app = create_app()
