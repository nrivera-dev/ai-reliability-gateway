"""Deterministic state-machine agent bounded by max steps, token budgets, and HITL gating."""

from __future__ import annotations

import json
import re
from typing import Any

from ai_gateway.config import Settings
from ai_gateway.gateway.llm_client import GeminiClient, LLMClient
from ai_gateway.gateway.pricing import estimate_cost_usd
from ai_gateway.gateway.resilience import ResilientExecutor
from ai_gateway.mcp_server.security import B2BMCPToolbox, MCPSecurityError
from ai_gateway.models import (
    AgentRunRequest,
    AgentRunResponse,
    AgentState,
    AgentStepDecision,
    AgentTraceStep,
    PendingApprovalAction,
    RetrievalHit,
)
from ai_gateway.retrieval.hybrid_store import HybridStore

PROMPT_INJECTION_RE = re.compile(
    r"(ignore (?:all |previous |prior )?instructions|"
    r"system prompt|bypass (?:auth|token|security)|"
    r"drop table|execute raw sql|;\s*delete\b)",
    re.IGNORECASE,
)

READ_ONLY_TOOLS = {
    "lookup_product_by_sku",
    "get_purchase_order",
    "list_low_stock_products",
}


def _build_agent_prompt(
    *,
    query: str,
    hits: list[RetrievalHit],
    observations: list[dict[str, Any]],
    step_num: int,
    max_steps: int,
) -> str:
    doc_context = "\n\n".join(
        f"[{h.chunk.chunk_id} | {h.chunk.source_name}]\n{h.chunk.text}" for h in hits
    ) or "NO_DOC_CONTEXT"
    obs_text = json.dumps(observations, ensure_ascii=True) if observations else "[]"
    schema_json = json.dumps(AgentStepDecision.model_json_schema(), ensure_ascii=True)

    return (
        "You are a deterministic B2B operations agent running inside a bounded state machine.\n"
        f"Current decision step: {step_num}/{max_steps}.\n\n"
        "AVAILABLE MCP TOOLS:\n"
        "1. lookup_product_by_sku(sku: str) -> Live SQLite stock, price, certification.\n"
        "2. get_purchase_order(order_id: str) -> Live purchase order status & delivery info.\n"
        "3. list_low_stock_products(max_stock: int) -> SKUs with stock <= max_stock.\n"
        "4. propose_order_dispatch_note(order_id: str, note: str) -> Stages a dispatch/update note "
        "for HUMAN APPROVAL (never auto-executes writes).\n\n"
        "RULES:\n"
        "- Use 'call_tool' when live SQLite stock/order verification is needed or not yet checked.\n"
        "- Use 'request_human_approval' (or call propose_order_dispatch_note) if user asks to update, "
        "dispatch, modify, or approve an order.\n"
        "- Use 'final_answer' once you have verified both PDF context and required SQLite facts.\n"
        "- Use 'abstain' if facts are missing; NEVER invent SKUs, stock, or prices.\n\n"
        f"PDF CONTEXT:\n{doc_context}\n\n"
        f"TOOL OBSERVATIONS SO FAR:\n{obs_text}\n\n"
        f"USER REQUEST:\n{query}\n\n"
        f"Return ONLY valid JSON matching:\n{schema_json}"
    )


class DeterministicB2BAgent:
    """Bounded state machine pairing Hybrid RAG with an authenticated private MCP toolbox."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: HybridStore,
        toolbox: B2BMCPToolbox,
        llm_client: LLMClient | None = None,
        retry_base_delay: float = 0.3,
    ) -> None:
        self.settings = settings
        self.store = store
        self.toolbox = toolbox
        self._llm_client = llm_client
        self._retry_base_delay = retry_base_delay

    def _get_executor(self) -> ResilientExecutor:
        if self._llm_client is not None:
            client = self._llm_client
        else:
            if (
                not self.settings.gemini_api_key
                or self.settings.gemini_api_key == "your_gemini_api_key_here"
            ):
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

    def _dispatch_mcp_tool(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        *,
        session_id: str,
    ) -> tuple[str, dict[str, Any] | PendingApprovalAction]:
        token = self.settings.mcp_auth_token
        if tool_name == "lookup_product_by_sku":
            res = self.toolbox.lookup_product_by_sku(
                sku=str(tool_args.get("sku", "")),
                auth_token=token,
                session_id=session_id,
            )
            return "OK", res
        if tool_name == "get_purchase_order":
            res = self.toolbox.get_purchase_order(
                order_id=str(tool_args.get("order_id", "")),
                auth_token=token,
                session_id=session_id,
            )
            return "OK", res
        if tool_name == "list_low_stock_products":
            raw_max = tool_args.get("max_stock", 30)
            res = self.toolbox.list_low_stock_products(
                max_stock=int(raw_max),
                auth_token=token,
                session_id=session_id,
            )
            return "OK", res
        if tool_name == "propose_order_dispatch_note":
            staged = self.toolbox.propose_order_dispatch_note(
                order_id=str(tool_args.get("order_id", "")),
                note=str(tool_args.get("note", "")),
                auth_token=token,
                session_id=session_id,
            )
            return "HITL_STAGED", staged

        raise ValueError(f"Unknown or forbidden MCP tool: {tool_name!r}")

    def run(self, request: AgentRunRequest) -> AgentRunResponse:
        """Execute deterministic state transitions until a terminal state is reached."""
        max_steps = request.max_steps or self.settings.agent_max_steps
        max_tokens = request.max_tokens or self.settings.agent_max_session_tokens

        trace: list[AgentTraceStep] = []
        observations: list[dict[str, Any]] = []
        total_tokens = 0
        total_cost = 0.0
        model_used = self.settings.gemini_strong_model

        # State 1: INGEST_INPUT (pre-LLM injection firewall)
        if PROMPT_INJECTION_RE.search(request.query):
            trace.append(
                AgentTraceStep(
                    step_number=1,
                    state=AgentState.BLOCKED,
                    action="input_firewall",
                    detail="Blocked potential prompt injection or raw SQL directive.",
                )
            )
            return AgentRunResponse(
                session_id=request.session_id,
                final_state=AgentState.BLOCKED,
                answer="Solicitud bloqueada por politica de seguridad (deteccion de inyeccion o SQL no permitido).",
                steps_taken=1,
                total_tokens=0,
                estimated_cost_usd=0.0,
                model_used="policy-firewall",
                trace=trace,
            )

        trace.append(
            AgentTraceStep(
                step_number=1,
                state=AgentState.INGEST_INPUT,
                action="validate_input",
                detail="Input cleared security screen.",
            )
        )

        # State 2: RETRIEVE_DOCS
        hits = self.store.search(request.query, top_k=4, mode="hybrid")
        trace.append(
            AgentTraceStep(
                step_number=2,
                state=AgentState.RETRIEVE_DOCS,
                action="hybrid_retrieve",
                detail=f"Retrieved {len(hits)} chunks.",
            )
        )

        executor = self._get_executor()
        model_chain = [self.settings.gemini_strong_model]
        if self.settings.gemini_fast_model != self.settings.gemini_strong_model:
            model_chain.append(self.settings.gemini_fast_model)

        # State 3 <-> 4: Bounded DECIDE_NEXT_STEP / EXECUTE_TOOL loop
        for step_idx in range(1, max_steps + 1):
            if total_tokens >= max_tokens:
                trace.append(
                    AgentTraceStep(
                        step_number=len(trace) + 1,
                        state=AgentState.BUDGET_EXCEEDED,
                        action="check_token_budget",
                        tokens_used=total_tokens,
                        detail=f"Session tokens ({total_tokens}) reached cap ({max_tokens}).",
                    )
                )
                return AgentRunResponse(
                    session_id=request.session_id,
                    final_state=AgentState.BUDGET_EXCEEDED,
                    answer="Ejecucion detenida: se alcanzo el presupuesto maximo de tokens de la sesion.",
                    steps_taken=len(trace),
                    total_tokens=total_tokens,
                    estimated_cost_usd=round(total_cost, 8),
                    model_used=model_used,
                    trace=trace,
                )

            prompt = _build_agent_prompt(
                query=request.query,
                hits=hits,
                observations=observations,
                step_num=step_idx,
                max_steps=max_steps,
            )
            outcome = executor.generate_structured(
                prompt,
                schema=AgentStepDecision,
                models=model_chain,
            )
            decision = AgentStepDecision.model_validate(outcome.parsed)
            step_tokens = outcome.input_tokens + outcome.output_tokens
            total_tokens += step_tokens
            total_cost += estimate_cost_usd(
                outcome.model_used, outcome.input_tokens, outcome.output_tokens
            )
            model_used = outcome.model_used

            trace.append(
                AgentTraceStep(
                    step_number=len(trace) + 1,
                    state=AgentState.DECIDE_NEXT_STEP,
                    action=decision.action,
                    tool_name=decision.tool_name,
                    tokens_used=step_tokens,
                    detail=f"Model {outcome.model_used} proposed '{decision.action}'.",
                )
            )

            if total_tokens > max_tokens:
                trace.append(
                    AgentTraceStep(
                        step_number=len(trace) + 1,
                        state=AgentState.BUDGET_EXCEEDED,
                        action="post_step_token_cap",
                        tokens_used=total_tokens,
                        detail=f"Session tokens ({total_tokens}) exceeded cap ({max_tokens}).",
                    )
                )
                return AgentRunResponse(
                    session_id=request.session_id,
                    final_state=AgentState.BUDGET_EXCEEDED,
                    answer="Ejecucion detenida al superar el limite de tokens configurado para la sesion.",
                    steps_taken=len(trace),
                    total_tokens=total_tokens,
                    estimated_cost_usd=round(total_cost, 8),
                    model_used=model_used,
                    trace=trace,
                )

            if decision.action == "abstain":
                trace.append(
                    AgentTraceStep(
                        step_number=len(trace) + 1,
                        state=AgentState.ABSTAINED,
                        action="abstain",
                        detail=decision.answer or "Insufficient evidence.",
                    )
                )
                return AgentRunResponse(
                    session_id=request.session_id,
                    final_state=AgentState.ABSTAINED,
                    answer=decision.answer or "No hay evidencia suficiente para responder con certeza.",
                    citations=decision.citations,
                    steps_taken=len(trace),
                    total_tokens=total_tokens,
                    estimated_cost_usd=round(total_cost, 8),
                    model_used=model_used,
                    trace=trace,
                )

            if decision.action == "final_answer":
                trace.append(
                    AgentTraceStep(
                        step_number=len(trace) + 1,
                        state=AgentState.COMPLETED,
                        action="final_answer",
                        detail="Delivered grounded final answer.",
                    )
                )
                return AgentRunResponse(
                    session_id=request.session_id,
                    final_state=AgentState.COMPLETED,
                    answer=decision.answer,
                    citations=decision.citations,
                    steps_taken=len(trace),
                    total_tokens=total_tokens,
                    estimated_cost_usd=round(total_cost, 8),
                    model_used=model_used,
                    trace=trace,
                )

            if decision.action == "request_human_approval":
                order_id = str(decision.tool_args.get("order_id", "OC-2026-8841"))
                note = str(
                    decision.tool_args.get("note")
                    or decision.approval_reason
                    or "Actualizacion de despacho solicitada por agente."
                )
                staged = self.toolbox.propose_order_dispatch_note(
                    order_id=order_id,
                    note=note,
                    auth_token=self.settings.mcp_auth_token,
                    session_id=request.session_id,
                )
                trace.append(
                    AgentTraceStep(
                        step_number=len(trace) + 1,
                        state=AgentState.NEEDS_HUMAN_APPROVAL,
                        action="stage_hitl_approval",
                        tool_name="propose_order_dispatch_note",
                        tool_status="PENDING",
                        detail=f"Staged approval {staged.approval_id} for order {staged.order_id}.",
                    )
                )
                return AgentRunResponse(
                    session_id=request.session_id,
                    final_state=AgentState.NEEDS_HUMAN_APPROVAL,
                    answer=decision.answer
                    or f"Accion sensible detenida para aprobacion humana ({staged.approval_id}).",
                    citations=decision.citations,
                    pending_approval=staged,
                    steps_taken=len(trace),
                    total_tokens=total_tokens,
                    estimated_cost_usd=round(total_cost, 8),
                    model_used=model_used,
                    trace=trace,
                )

            # EXECUTE_TOOL
            tool_name = decision.tool_name or ""
            try:
                status, result = self._dispatch_mcp_tool(
                    tool_name,
                    decision.tool_args,
                    session_id=request.session_id,
                )
            except (MCPSecurityError, ValueError) as sec_err:
                trace.append(
                    AgentTraceStep(
                        step_number=len(trace) + 1,
                        state=AgentState.BLOCKED,
                        action="execute_tool",
                        tool_name=tool_name,
                        tool_status=f"BLOCKED:{type(sec_err).__name__}",
                        detail=str(sec_err),
                    )
                )
                return AgentRunResponse(
                    session_id=request.session_id,
                    final_state=AgentState.BLOCKED,
                    answer=f"Herramienta MCP bloqueada por seguridad: {sec_err}",
                    steps_taken=len(trace),
                    total_tokens=total_tokens,
                    estimated_cost_usd=round(total_cost, 8),
                    model_used=model_used,
                    trace=trace,
                )

            if isinstance(result, PendingApprovalAction):
                trace.append(
                    AgentTraceStep(
                        step_number=len(trace) + 1,
                        state=AgentState.NEEDS_HUMAN_APPROVAL,
                        action="execute_tool",
                        tool_name=tool_name,
                        tool_status=status,
                        detail=f"Staged {result.approval_id} awaiting human sign-off.",
                    )
                )
                return AgentRunResponse(
                    session_id=request.session_id,
                    final_state=AgentState.NEEDS_HUMAN_APPROVAL,
                    answer=f"Propuesta {result.approval_id} creada. Requiere aprobacion humana antes de aplicar.",
                    pending_approval=result,
                    steps_taken=len(trace),
                    total_tokens=total_tokens,
                    estimated_cost_usd=round(total_cost, 8),
                    model_used=model_used,
                    trace=trace,
                )

            observations.append({"tool": tool_name, "args": decision.tool_args, "result": result})
            trace.append(
                AgentTraceStep(
                    step_number=len(trace) + 1,
                    state=AgentState.EXECUTE_TOOL,
                    action="execute_tool",
                    tool_name=tool_name,
                    tool_status=status,
                    detail=f"Tool {tool_name} returned read-only data.",
                )
            )

        # Max steps exhausted safely
        trace.append(
            AgentTraceStep(
                step_number=len(trace) + 1,
                state=AgentState.BUDGET_EXCEEDED,
                action="max_steps_guard",
                detail=f"Stopped after reaching max_steps={max_steps}.",
            )
        )
        return AgentRunResponse(
            session_id=request.session_id,
            final_state=AgentState.BUDGET_EXCEEDED,
            answer=f"Ejecucion detenida de forma segura al alcanzar el limite de pasos ({max_steps}).",
            steps_taken=len(trace),
            total_tokens=total_tokens,
            estimated_cost_usd=round(total_cost, 8),
            model_used=model_used,
            trace=trace,
        )
