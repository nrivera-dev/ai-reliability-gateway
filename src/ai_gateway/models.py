"""Strict Pydantic v2 schemas for document ingestion, retrieval, and API contracts."""

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class BlockType(str, Enum):
    """Logical structural block extracted from a source PDF."""

    HEADING = "heading"
    PARAGRAPH = "paragraph"
    TABLE = "table"


class ParsedBlock(BaseModel):
    """Single layout-ordered block parsed from a PDF page."""

    page_number: int = Field(ge=1)
    block_type: BlockType
    text: str = Field(min_length=1)
    column_index: int = Field(default=0, ge=0)
    bbox: tuple[float, float, float, float] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class DocumentChunk(BaseModel):
    """Self-contained chunk stored for hybrid BM25 + vector indexing."""

    chunk_id: str = Field(min_length=1)
    doc_id: str = Field(min_length=1)
    source_name: str = Field(min_length=1)
    page_start: int = Field(ge=1)
    page_end: int = Field(ge=1)
    block_type: BlockType
    section_title: str = ""
    text: str = Field(min_length=1)
    sku_codes: list[str] = Field(default_factory=list)


class RetrievalHit(BaseModel):
    """Ranked search hit returned by vector, BM25, or hybrid RRF retrieval."""

    chunk: DocumentChunk
    score: float
    bm25_rank: int | None = None
    vector_rank: int | None = None
    retrieval_mode: str


class IngestResponse(BaseModel):
    """Summary returned after ingesting a PDF into the hybrid store."""

    doc_id: str
    source_name: str
    pages_parsed: int
    blocks_extracted: int
    tables_detected: int
    chunks_indexed: int


class RetrieveRequest(BaseModel):
    """Query payload for hybrid or ablated retrieval."""

    query: str = Field(min_length=1, max_length=1000)
    top_k: int = Field(default=5, ge=1, le=20)
    mode: str = Field(default="hybrid", pattern="^(hybrid|vector|bm25)$")


class RetrieveResponse(BaseModel):
    """Structured retrieval results returned by the gateway."""

    query: str
    mode: str
    hits: list[RetrievalHit]


class B2BStructuredAnswer(BaseModel):
    """Strict structured output expected from the LLM over B2B context."""

    answer: str = Field(min_length=1)
    citations: list[str] = Field(default_factory=list)
    confidence: Literal["high", "medium", "low"] = "medium"
    abstained: bool = False


class AskRequest(BaseModel):
    """End-to-end RAG + Gateway request payload."""

    query: str = Field(min_length=1, max_length=1500)
    top_k: int = Field(default=4, ge=1, le=12)
    use_cache: bool = True
    force_tier: Literal["fast", "strong"] | None = None


class AskResponse(BaseModel):
    """Structured answer plus full cache, routing, resilience, and cost telemetry."""

    query: str
    answer: str
    citations: list[str]
    confidence: Literal["high", "medium", "low"]
    abstained: bool
    cache_hit: bool
    cache_similarity: float
    routed_tier: str
    model_used: str
    fallback_used: bool
    repaired_json: bool
    attempts: int
    latency_ms: float
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float
    saved_usd: float
    routing_reasons: list[str] = Field(default_factory=list)
    retrieved_chunks: list[str] = Field(default_factory=list)


class AgentState(str, Enum):
    """Explicit deterministic states for the Week 3 agent state machine."""

    INGEST_INPUT = "INGEST_INPUT"
    RETRIEVE_DOCS = "RETRIEVE_DOCS"
    DECIDE_NEXT_STEP = "DECIDE_NEXT_STEP"
    EXECUTE_TOOL = "EXECUTE_TOOL"
    COMPLETED = "COMPLETED"
    NEEDS_HUMAN_APPROVAL = "NEEDS_HUMAN_APPROVAL"
    ABSTAINED = "ABSTAINED"
    BLOCKED = "BLOCKED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"


class AgentStepDecision(BaseModel):
    """Structured action proposed by the LLM inside DECIDE_NEXT_STEP."""

    action: Literal["call_tool", "final_answer", "request_human_approval", "abstain"]
    tool_name: str | None = None
    tool_args: dict[str, Any] = Field(default_factory=dict)
    answer: str = ""
    citations: list[str] = Field(default_factory=list)
    approval_reason: str = ""


class PendingApprovalAction(BaseModel):
    """Staged sensitive B2B action halted for explicit human sign-off."""

    approval_id: str
    order_id: str
    proposed_action: str
    note: str
    status: Literal["PENDING", "APPROVED", "REJECTED"] = "PENDING"
    reviewer: str | None = None


class AgentTraceStep(BaseModel):
    """Single audited transition inside a deterministic agent run."""

    step_number: int
    state: AgentState
    action: str
    tool_name: str | None = None
    tool_status: str | None = None
    tokens_used: int = 0
    detail: str = ""


class AgentRunRequest(BaseModel):
    """Request payload for running the Week 3 deterministic agent."""

    query: str = Field(min_length=1, max_length=1500)
    session_id: str = Field(default="default", min_length=1, max_length=64)
    max_steps: int | None = Field(default=None, ge=1, le=8)
    max_tokens: int | None = Field(default=None, ge=200, le=50000)


class AgentRunResponse(BaseModel):
    """Audited result returned by the deterministic state-machine agent."""

    session_id: str
    final_state: AgentState
    answer: str
    citations: list[str] = Field(default_factory=list)
    pending_approval: PendingApprovalAction | None = None
    steps_taken: int
    total_tokens: int
    estimated_cost_usd: float
    model_used: str
    trace: list[AgentTraceStep] = Field(default_factory=list)


class ApprovalDecisionRequest(BaseModel):
    """Human-in-the-Loop sign-off payload for staged write proposals."""

    approval_id: str = Field(min_length=1)
    approved: bool
    reviewer: str = Field(min_length=1, max_length=80)


class ApprovalDecisionResponse(BaseModel):
    """Updated approval state persisted in SQLite."""

    approval_id: str
    order_id: str
    status: Literal["PENDING", "APPROVED", "REJECTED"]
    reviewer: str
