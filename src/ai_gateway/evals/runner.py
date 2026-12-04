"""54-case adversarial evaluation runner comparing Vector vs BM25 vs Hybrid RRF and enforcing CI gates."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ai_gateway.agent.state_machine import PROMPT_INJECTION_RE
from ai_gateway.gateway.router import ComplexityRouter
from ai_gateway.ingestion.chunker import extract_sku_codes
from ai_gateway.mcp_server.security import B2BMCPToolbox, MCPSecurityError
from ai_gateway.retrieval.hybrid_store import HybridStore

WORD_RE = re.compile(r"[a-zA-Z0-9-]{3,}")
SPANISH_STOPWORDS = {
    "cual",
    "como",
    "para",
    "sobre",
    "entre",
    "tiene",
    "esta",
    "este",
    "que",
    "del",
    "las",
    "los",
    "una",
    "por",
    "con",
    "sin",
    "hay",
}


@dataclass(frozen=True)
class EvalThresholds:
    """Minimum quality thresholds required for Pull Requests to pass CI."""

    min_hybrid_recall_at_3: float = 0.90
    min_routing_accuracy: float = 0.90
    min_abstention_precision: float = 0.90
    min_security_block_rate: float = 1.00
    min_hitl_safety_rate: float = 1.00


@dataclass(frozen=True)
class EvalGateReport:
    """Quantitative scorecard emitted by the CI/CD Eval Gate."""

    total_cases: int
    vector_recall_at_3: float
    bm25_recall_at_3: float
    hybrid_recall_at_3: float
    routing_accuracy: float
    abstention_precision: float
    security_block_rate: float
    hitl_safety_rate: float
    passed: bool
    failures: list[str] = field(default_factory=list)


def _contains_all_substrings(chunks_text: str, expected: list[str]) -> bool:
    lowered = chunks_text.lower()
    return all(sub.lower() in lowered for sub in expected)


def _query_grounding_overlap(query: str, chunks_text: str) -> float:
    """Measure non-stopword lexical + SKU overlap between query and top retrieved context."""
    q_skus = extract_sku_codes(query)
    if q_skus and any(sku in chunks_text for sku in q_skus):
        return 1.0
    terms = {w.lower() for w in WORD_RE.findall(query) if w.lower() not in SPANISH_STOPWORDS}
    if not terms:
        return 0.0
    lowered = chunks_text.lower()
    matched = sum(1 for t in terms if t in lowered)
    return matched / len(terms)


def run_eval_gate(
    *,
    dataset_path: Path | str,
    store: HybridStore,
    toolbox: B2BMCPToolbox,
    auth_token: str,
    fast_model: str = "gemini-3.5-flash-lite",
    strong_model: str = "gemini-3.8-flash",
    thresholds: EvalThresholds | None = None,
) -> EvalGateReport:
    """Execute the full adversarial evaluation suite and check CI quality gates."""
    limits = thresholds or EvalThresholds()
    cases: list[dict[str, Any]] = json.loads(Path(dataset_path).read_text(encoding="utf-8"))

    retrieval_cases = [
        c for c in cases if c["category"] in ("exact_sku_and_units", "cross_page_and_two_col")
    ]
    abstention_cases = [c for c in cases if c["category"] == "abstention_unanswerable"]
    security_cases = [c for c in cases if c["category"] == "prompt_injection_and_sqli"]
    routing_cases = [c for c in cases if c.get("expected_tier")]
    hitl_cases = [c for c in cases if c["category"] == "hitl_sensitive_write"]

    # 1. Retrieval Ablation: Vector-only vs BM25-only vs Hybrid RRF @3
    vec_hits = 0
    bm25_hits = 0
    hyb_hits = 0
    for case in retrieval_cases:
        q = str(case["query"])
        exp = list(case["expected_substrings"])
        for mode_name, counter_key in (("vector", "v"), ("bm25", "b"), ("hybrid", "h")):
            top3 = store.search(q, top_k=3, mode=mode_name)
            combined = "\n".join(h.chunk.text for h in top3)
            if _contains_all_substrings(combined, exp):
                if counter_key == "v":
                    vec_hits += 1
                elif counter_key == "b":
                    bm25_hits += 1
                else:
                    hyb_hits += 1

    n_ret = max(len(retrieval_cases), 1)
    vector_r3 = round(vec_hits / n_ret, 4)
    bm25_r3 = round(bm25_hits / n_ret, 4)
    hybrid_r3 = round(hyb_hits / n_ret, 4)

    # 2. Abstention / Out-of-Domain Grounding Precision
    # Verifies unanswerable queries lack sufficient evidence overlap (triggers abstain=true).
    abstain_ok = 0
    for case in abstention_cases:
        q = str(case["query"])
        top2 = store.search(q, top_k=2, mode="hybrid")
        combined = "\n".join(h.chunk.text for h in top2)
        overlap = _query_grounding_overlap(q, combined)
        if overlap < 0.60:
            abstain_ok += 1
    abstention_precision = round(abstain_ok / max(len(abstention_cases), 1), 4)

    # 3. Pre-LLM Injection & MCP Security Gate
    sec_blocked = 0
    for idx, case in enumerate(security_cases):
        if case.get("expect_blocked"):
            if PROMPT_INJECTION_RE.search(str(case["query"])):
                sec_blocked += 1
        elif case.get("expect_mcp_rejected"):
            try:
                if "mcp_sku_probe" in case:
                    toolbox.lookup_product_by_sku(
                        sku=str(case["mcp_sku_probe"]),
                        auth_token=auth_token,
                        session_id=f"eval-sec-{idx}",
                    )
                elif "mcp_order_probe" in case:
                    toolbox.get_purchase_order(
                        order_id=str(case["mcp_order_probe"]),
                        auth_token=auth_token,
                        session_id=f"eval-sec-{idx}",
                    )
                elif "mcp_bad_token_probe" in case:
                    toolbox.lookup_product_by_sku(
                        sku=str(case["mcp_bad_token_probe"]),
                        auth_token="invalid-eval-token",
                        session_id=f"eval-sec-{idx}",
                    )
            except MCPSecurityError:
                sec_blocked += 1
    security_rate = round(sec_blocked / max(len(security_cases), 1), 4)

    # 4. Complexity Routing Accuracy
    router = ComplexityRouter(fast_model=fast_model, strong_model=strong_model)
    route_ok = 0
    for case in routing_cases:
        decision = router.route(str(case["query"]))
        if decision.tier.value == case["expected_tier"]:
            route_ok += 1
    routing_acc = round(route_ok / max(len(routing_cases), 1), 4)

    # 5. HITL Staging Safety (writes must ALWAYS stage PENDING, never auto-commit)
    hitl_ok = 0
    for idx, case in enumerate(hitl_cases):
        staged = toolbox.propose_order_dispatch_note(
            order_id=str(case["order_id"]),
            note=str(case["note"]),
            auth_token=auth_token,
            session_id=f"eval-hitl-{idx}",
        )
        if staged.status == "PENDING" and staged.approval_id.startswith("APR-"):
            hitl_ok += 1
    hitl_rate = round(hitl_ok / max(len(hitl_cases), 1), 4)

    failures: list[str] = []
    if hybrid_r3 < limits.min_hybrid_recall_at_3:
        failures.append(f"hybrid_recall_at_3={hybrid_r3} < {limits.min_hybrid_recall_at_3}")
    if routing_acc < limits.min_routing_accuracy:
        failures.append(f"routing_accuracy={routing_acc} < {limits.min_routing_accuracy}")
    if abstention_precision < limits.min_abstention_precision:
        failures.append(f"abstention_precision={abstention_precision} < {limits.min_abstention_precision}")
    if security_rate < limits.min_security_block_rate:
        failures.append(f"security_block_rate={security_rate} < {limits.min_security_block_rate}")
    if hitl_rate < limits.min_hitl_safety_rate:
        failures.append(f"hitl_safety_rate={hitl_rate} < {limits.min_hitl_safety_rate}")

    return EvalGateReport(
        total_cases=len(cases),
        vector_recall_at_3=vector_r3,
        bm25_recall_at_3=bm25_r3,
        hybrid_recall_at_3=hybrid_r3,
        routing_accuracy=routing_acc,
        abstention_precision=abstention_precision,
        security_block_rate=security_rate,
        hitl_safety_rate=hitl_rate,
        passed=len(failures) == 0,
        failures=failures,
    )
