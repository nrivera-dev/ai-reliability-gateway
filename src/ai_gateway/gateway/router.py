"""Deterministic <1ms complexity router balancing fast vs strong LLM tiers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum

from ai_gateway.ingestion.chunker import extract_sku_codes


class ModelTier(str, Enum):
    """Target LLM capability tier."""

    FAST = "fast"
    STRONG = "strong"


COMPLEX_CUES_RE = re.compile(
    r"\b(calcula|calcular|total|suma|diferencia|compara|comparar|penalidad|"
    r"multa|descuento|incumplimiento|cruzando|verifica|verificar|incompatible|"
    r"garantia|anulada|condiciones|resumen completo|versus|vs)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RoutingDecision:
    """Explainable routing telemetry logged with every gateway execution."""

    tier: ModelTier
    model: str
    complexity_score: int
    reasons: list[str] = field(default_factory=list)


class ComplexityRouter:
    """Routes simple lookups to the fast/lite model and multi-step reasoning to the strong model."""

    def __init__(
        self,
        *,
        fast_model: str,
        strong_model: str,
        complexity_threshold: int = 2,
    ) -> None:
        self.fast_model = fast_model
        self.strong_model = strong_model
        self.complexity_threshold = complexity_threshold

    def route(
        self,
        query: str,
        *,
        context_chars: int = 0,
        table_chunks: int = 0,
        force_tier: ModelTier | None = None,
    ) -> RoutingDecision:
        """Select fast or strong tier deterministically without an extra router LLM call."""
        if force_tier == ModelTier.FAST:
            return RoutingDecision(ModelTier.FAST, self.fast_model, 0, ["forced:fast"])
        if force_tier == ModelTier.STRONG:
            return RoutingDecision(ModelTier.STRONG, self.strong_model, 99, ["forced:strong"])

        score = 0
        reasons: list[str] = []

        cues = sorted({m.group(0).lower() for m in COMPLEX_CUES_RE.finditer(query)})
        if cues:
            score += 2
            reasons.append(f"reasoning_cues:{','.join(cues)}")

        skus = extract_sku_codes(query)
        if len(skus) >= 2:
            score += 2
            reasons.append(f"multi_sku:{len(skus)}")

        if len(query.split()) >= 18:
            score += 1
            reasons.append("long_query")

        if context_chars >= 1800:
            score += 1
            reasons.append(f"large_context:{context_chars}")

        if table_chunks >= 2:
            score += 1
            reasons.append(f"multi_table:{table_chunks}")

        if score >= self.complexity_threshold:
            return RoutingDecision(
                tier=ModelTier.STRONG,
                model=self.strong_model,
                complexity_score=score,
                reasons=reasons,
            )

        return RoutingDecision(
            tier=ModelTier.FAST,
            model=self.fast_model,
            complexity_score=score,
            reasons=reasons or ["simple_lookup"],
        )
