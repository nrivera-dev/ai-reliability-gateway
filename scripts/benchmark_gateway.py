"""Reproducible Week 2 benchmark comparing Baseline Strong-Only vs Gateway (Cache + Router)."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (ROOT_DIR, SRC_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from ai_gateway.config import get_settings
from ai_gateway.gateway.llm_client import LLMResult
from ai_gateway.gateway.service import GatewayService
from ai_gateway.ingestion import chunk_blocks, parse_pdf_file
from ai_gateway.models import AskRequest
from ai_gateway.retrieval.hybrid_store import HybridStore
from scripts.seed_b2b_fixtures import build_purchase_order_pdf, build_technical_catalog_pdf

BENCHMARK_QUERIES = [
    "Cual es el precio unitario de VALV-4402-INOX?",
    "Precio unitario de VALV-4402-INOX",  # paraphrase -> cache hit
    "Cual es la presentacion de CEMENT-GRIS-50KG?",
    "Presentacion de CEMENT-GRIS-50KG?",  # near-identical repeat -> cache hit
    "Que certificado exige CABLE-THHN-12AWG?",
    "Calcula el total y verifica la penalidad por retraso de 48 horas si faltan VALV-4402-INOX y CABLE-THHN-12AWG",
    "Compara la presion maxima y torque entre COMP-R410A-3HP y VALV-EXP-025",
    "Que sonda incluye TERM-DIG-STC1000?",
]


class SimulatedLatencyLLM:
    """Deterministic simulator mirroring real Fast vs Strong latency and token footprints."""

    def generate(self, prompt: str, *, model: str) -> LLMResult:
        is_strong = "3.8" in model or "pro" in model
        time.sleep(0.18 if is_strong else 0.05)
        payload = {
            "answer": "Respuesta verificada con base en ficha tecnica / orden de compra.",
            "citations": ["orden_compra_OC-2026-8841::chunk-002"],
            "confidence": "high",
            "abstained": False,
        }
        return LLMResult(
            text=json.dumps(payload),
            model=model,
            input_tokens=620,
            output_tokens=85,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark Baseline vs Semantic Gateway.")
    parser.add_argument("--live", action="store_true", help="Use live Gemini API from .env")
    args = parser.parse_args()

    cfg = get_settings()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        po_pdf = tmp_dir / "orden_compra_OC-2026-8841.pdf"
        tech_pdf = tmp_dir / "ficha_tecnica_equipos_frio.pdf"
        build_purchase_order_pdf(po_pdf)
        build_technical_catalog_pdf(tech_pdf)

        store = HybridStore(db_path=tmp_dir / "bench.db")
        for pdf in (po_pdf, tech_pdf):
            blocks, _ = parse_pdf_file(pdf)
            store.upsert_chunks(chunk_blocks(blocks, doc_id=pdf.stem, source_name=pdf.name))

        llm = None if args.live else SimulatedLatencyLLM()

        # 1. Baseline: force strong model on every query, cache disabled
        base_gw = GatewayService(
            settings=cfg.model_copy(update={"sqlite_db_path": tmp_dir / "base.db"}),
            store=store,
            llm_client=llm,
        )
        base_latencies: list[float] = []
        base_cost = 0.0
        for q in BENCHMARK_QUERIES:
            r = base_gw.ask(AskRequest(query=q, use_cache=False, force_tier="strong"))
            base_latencies.append(r.latency_ms)
            base_cost += r.estimated_cost_usd

        # 2. Gateway: Semantic Cache (threshold 0.85 for local hash) + Dynamic Router
        opt_settings = cfg.model_copy(
            update={"sqlite_db_path": tmp_dir / "opt.db", "semantic_cache_threshold": 0.82}
        )
        opt_gw = GatewayService(settings=opt_settings, store=store, llm_client=llm)
        opt_latencies: list[float] = []
        opt_cost = 0.0
        cache_hits = 0
        fast_routes = 0
        strong_routes = 0
        fallbacks = 0
        for q in BENCHMARK_QUERIES:
            r = opt_gw.ask(AskRequest(query=q, use_cache=True))
            opt_latencies.append(r.latency_ms)
            opt_cost += r.estimated_cost_usd
            if r.cache_hit:
                cache_hits += 1
            elif r.routed_tier == "fast":
                fast_routes += 1
            else:
                strong_routes += 1
            if r.fallback_used:
                fallbacks += 1

        avg_base_ms = sum(base_latencies) / len(base_latencies)
        avg_opt_ms = sum(opt_latencies) / len(opt_latencies)
        cost_reduction = ((base_cost - opt_cost) / base_cost * 100.0) if base_cost > 0 else 0.0

        mode_label = "LIVE Gemini API" if args.live else "Simulated Latency/Token Benchmark"
        print(f"### Gateway Benchmark ({mode_label}, {len(BENCHMARK_QUERIES)} B2B queries)\n")
        print("| Metric | Baseline (Strong-Only, No Cache) | Gateway (Cache + Dynamic Router) |")
        print("|---|---:|---:|")
        print(f"| Avg Latency (ms) | {avg_base_ms:.1f} ms | {avg_opt_ms:.1f} ms |")
        print(f"| Total Cost (USD) | ${base_cost:.6f} | ${opt_cost:.6f} |")
        print(f"| Cache Hits | 0 / {len(BENCHMARK_QUERIES)} | {cache_hits} / {len(BENCHMARK_QUERIES)} |")
        print(f"| Fast vs Strong Routes | 0 / {len(BENCHMARK_QUERIES)} | {fast_routes} fast / {strong_routes} strong |")
        print(f"| Fallbacks Triggered | 0 | {fallbacks} |")
        print(f"\nEstimated cost reduction: **{cost_reduction:.1f}%**")


if __name__ == "__main__":
    main()
