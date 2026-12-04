"""CLI entrypoint for the CI/CD Quality & Retrieval Ablation Gate."""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (ROOT_DIR, SRC_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from ai_gateway.config import get_settings
from ai_gateway.evals.runner import EvalThresholds, run_eval_gate
from ai_gateway.ingestion import chunk_blocks, parse_pdf_file
from ai_gateway.mcp_server.security import B2BMCPToolbox
from ai_gateway.retrieval.hybrid_store import HybridStore
from scripts.seed_b2b_fixtures import (
    build_purchase_order_pdf,
    build_technical_catalog_pdf,
    seed_sqlite_db,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 54-case AI Reliability Eval Gate.")
    parser.add_argument("--strict", action="store_true", help="Exit 1 if any gate fails.")
    parser.add_argument(
        "--dataset",
        default=str(ROOT_DIR / "data" / "evals" / "golden_dataset.json"),
        help="Path to golden dataset JSON.",
    )
    args = parser.parse_args()

    cfg = get_settings()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        db_path = tmp_dir / "eval_gate.db"
        seed_sqlite_db(db_path)

        po_pdf = tmp_dir / "orden_compra_OC-2026-8841.pdf"
        tech_pdf = tmp_dir / "ficha_tecnica_equipos_frio.pdf"
        build_purchase_order_pdf(po_pdf)
        build_technical_catalog_pdf(tech_pdf)

        store = HybridStore(db_path=db_path)
        for pdf in (po_pdf, tech_pdf):
            blocks, _ = parse_pdf_file(pdf)
            store.upsert_chunks(chunk_blocks(blocks, doc_id=pdf.stem, source_name=pdf.name))

        toolbox = B2BMCPToolbox(
            db_path=db_path,
            auth_token=cfg.mcp_auth_token,
            rate_limit_per_minute=100,
        )
        report = run_eval_gate(
            dataset_path=args.dataset,
            store=store,
            toolbox=toolbox,
            auth_token=cfg.mcp_auth_token,
            fast_model=cfg.gemini_fast_model,
            strong_model=cfg.gemini_strong_model,
            thresholds=EvalThresholds(),
        )

    print(f"### AI Reliability Eval Gate ({report.total_cases} adversarial cases)\n")
    print("| Metric | Result | Gate Status |")
    print("|---|---:|:---:|")
    print(f"| Vector-Only Recall@3 (Baseline) | {report.vector_recall_at_3:.1%} | baseline |")
    print(f"| BM25-Only Recall@3 | {report.bm25_recall_at_3:.1%} | reference |")
    print(f"| **Hybrid RRF Recall@3** | **{report.hybrid_recall_at_3:.1%}** | {'PASS' if report.hybrid_recall_at_3 >= 0.90 else 'FAIL'} |")
    print(f"| Complexity Routing Accuracy | {report.routing_accuracy:.1%} | {'PASS' if report.routing_accuracy >= 0.90 else 'FAIL'} |")
    print(f"| Unanswerable Abstention Precision | {report.abstention_precision:.1%} | {'PASS' if report.abstention_precision >= 0.90 else 'FAIL'} |")
    print(f"| Injection & MCP Security Block Rate | {report.security_block_rate:.1%} | {'PASS' if report.security_block_rate == 1.0 else 'FAIL'} |")
    print(f"| HITL Write-Staging Safety Rate | {report.hitl_safety_rate:.1%} | {'PASS' if report.hitl_safety_rate == 1.0 else 'FAIL'} |")

    if not report.passed:
        print("\nGATE FAILED:", "; ".join(report.failures))
        return 1 if args.strict else 0

    print("\nALL CI/CD QUALITY GATES PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
