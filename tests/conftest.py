"""Shared pytest fixtures for isolated ingestion, retrieval, and API tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from ai_gateway.api.main import create_app
from ai_gateway.config import Settings
from ai_gateway.ingestion import chunk_blocks, parse_pdf_file
from ai_gateway.retrieval.hybrid_store import HybridStore
from scripts.seed_b2b_fixtures import build_purchase_order_pdf, build_technical_catalog_pdf


@pytest.fixture()
def sample_pdfs(tmp_path: Path) -> tuple[Path, Path]:
    po_pdf = tmp_path / "orden_compra_OC-2026-8841.pdf"
    tech_pdf = tmp_path / "ficha_tecnica_equipos_frio.pdf"
    build_purchase_order_pdf(po_pdf)
    build_technical_catalog_pdf(tech_pdf)
    return po_pdf, tech_pdf


@pytest.fixture()
def populated_store(tmp_path: Path, sample_pdfs: tuple[Path, Path]) -> HybridStore:
    store = HybridStore(db_path=tmp_path / "test_gateway.db")
    for pdf_path in sample_pdfs:
        blocks, _pages = parse_pdf_file(pdf_path)
        chunks = chunk_blocks(blocks, doc_id=pdf_path.stem, source_name=pdf_path.name)
        store.upsert_chunks(chunks)
    return store


@pytest.fixture()
def api_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        sqlite_db_path=tmp_path / "api_test.db",
        embedding_backend="local",
        gemini_api_key="",
    )
    app = create_app(settings=settings)
    return TestClient(app)
