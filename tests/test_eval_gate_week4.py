"""Week 4 tests: OpenTelemetry ledger metrics, 54-case Eval Gate, and regression blocking."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from ai_gateway.api.main import create_app
from ai_gateway.config import Settings
from ai_gateway.evals.runner import EvalThresholds, run_eval_gate
from ai_gateway.gateway.llm_client import LLMResult
from ai_gateway.ingestion import chunk_blocks, parse_pdf_file
from ai_gateway.mcp_server.security import B2BMCPToolbox
from ai_gateway.models import BlockType, DocumentChunk
from ai_gateway.retrieval.hybrid_store import HybridStore
from scripts.seed_b2b_fixtures import (
    build_purchase_order_pdf,
    build_technical_catalog_pdf,
    seed_sqlite_db,
)

GOLDEN_PATH = Path(__file__).resolve().parents[1] / "data" / "evals" / "golden_dataset.json"


class TelemetryFakeLLM:
    def generate(self, prompt: str, *, model: str) -> LLMResult:
        return LLMResult(
            text='{"answer":"$184.000","citations":["c1"],"confidence":"high","abstained":false}',
            model=model,
            input_tokens=300,
            output_tokens=40,
        )


def test_telemetry_records_traces_and_percentiles(tmp_path: Path, sample_pdfs: tuple[Path, Path]) -> None:
    po_pdf, _ = sample_pdfs
    settings = Settings(
        sqlite_db_path=tmp_path / "telemetry.db",
        semantic_cache_threshold=0.80,
        gemini_api_key="",
    )
    app = create_app(settings=settings, llm_client=TelemetryFakeLLM(), retry_base_delay=0.0)
    client = TestClient(app)

    assert client.post("/ingest", json={"pdf_path": str(po_pdf)}).status_code == 200
    assert client.post("/ask", json={"query": "Cual es el precio unitario de VALV-4402-INOX?"}).status_code == 200
    assert client.post("/ask", json={"query": "Precio unitario de VALV-4402-INOX"}).status_code == 200

    metrics = client.get("/metrics/telemetry").json()
    assert metrics["total_traces"] == 2
    assert metrics["cache_hit_rate"] == 0.5
    assert metrics["p50_latency_ms"] >= 0.0
    assert metrics["p95_latency_ms"] >= metrics["p50_latency_ms"]


def test_eval_gate_passes_54_cases_and_hybrid_beats_vector(tmp_path: Path) -> None:
    db_path = tmp_path / "eval.db"
    seed_sqlite_db(db_path)

    po_pdf = tmp_path / "orden_compra_OC-2026-8841.pdf"
    tech_pdf = tmp_path / "ficha_tecnica_equipos_frio.pdf"
    build_purchase_order_pdf(po_pdf)
    build_technical_catalog_pdf(tech_pdf)

    store = HybridStore(db_path=db_path)
    for pdf in (po_pdf, tech_pdf):
        blocks, _ = parse_pdf_file(pdf)
        store.upsert_chunks(chunk_blocks(blocks, doc_id=pdf.stem, source_name=pdf.name))

    toolbox = B2BMCPToolbox(db_path=db_path, auth_token="eval-secret", rate_limit_per_minute=100)
    report = run_eval_gate(
        dataset_path=GOLDEN_PATH,
        store=store,
        toolbox=toolbox,
        auth_token="eval-secret",
        thresholds=EvalThresholds(),
    )

    assert report.total_cases == 54
    assert report.passed is True, f"Unexpected failures: {report.failures}"
    assert report.hybrid_recall_at_3 >= report.vector_recall_at_3
    assert report.security_block_rate == 1.0
    assert report.hitl_safety_rate == 1.0


def test_eval_gate_blocks_regression_when_retrieval_degrades(tmp_path: Path) -> None:
    db_path = tmp_path / "broken_eval.db"
    seed_sqlite_db(db_path)

    # Simulate a broken ingestion deploy containing only irrelevant noise
    broken_store = HybridStore(db_path=db_path)
    broken_store.upsert_chunks(
        [
            DocumentChunk(
                chunk_id="noise::001",
                doc_id="noise",
                source_name="noise.pdf",
                page_start=1,
                page_end=1,
                block_type=BlockType.PARAGRAPH,
                text="Documento generico sin informacion de precios, SKUs ni clausulas.",
            )
        ]
    )
    toolbox = B2BMCPToolbox(db_path=db_path, auth_token="eval-secret", rate_limit_per_minute=100)
    report = run_eval_gate(
        dataset_path=GOLDEN_PATH,
        store=broken_store,
        toolbox=toolbox,
        auth_token="eval-secret",
        thresholds=EvalThresholds(),
    )

    assert report.passed is False
    assert any("hybrid_recall_at_3" in f for f in report.failures)


def test_demo_console_and_eval_gate_endpoint(tmp_path: Path) -> None:
    db_path = tmp_path / "demo.db"
    seed_sqlite_db(db_path)
    settings = Settings(
        sqlite_db_path=db_path,
        embedding_backend="local",
        gemini_api_key="",
    )
    app = create_app(settings=settings, llm_client=TelemetryFakeLLM(), retry_base_delay=0.0)
    client = TestClient(app)

    demo_res = client.get("/demo")
    assert demo_res.status_code == 200
    assert "AI Reliability Gateway" in demo_res.text
    assert "Run Auto-Play Demo" in demo_res.text

    eval_res = client.get("/eval-gate/run")
    assert eval_res.status_code == 200
    payload = eval_res.json()
    assert payload["total_cases"] == 54
    assert payload["passed"] is True
