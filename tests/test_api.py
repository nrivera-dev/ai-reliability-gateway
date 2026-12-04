"""API integration tests for ingestion and retrieval endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient


def test_health_endpoint(api_client: TestClient) -> None:
    resp = api_client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["embedding_backend"] == "local"


def test_ingest_and_retrieve_flow(api_client: TestClient, sample_pdfs: tuple[Path, Path]) -> None:
    po_pdf, _tech_pdf = sample_pdfs
    ingest_resp = api_client.post("/ingest", json={"pdf_path": str(po_pdf)})
    assert ingest_resp.status_code == 200
    data = ingest_resp.json()
    assert data["pages_parsed"] == 2
    assert data["tables_detected"] == 1
    assert data["chunks_indexed"] >= 2

    ret_resp = api_client.post(
        "/retrieve",
        json={"query": "retencion penalidad retraso 48 horas", "top_k": 3, "mode": "hybrid"},
    )
    assert ret_resp.status_code == 200
    hits = ret_resp.json()["hits"]
    assert hits
    assert any("penalidad del 1.5% diario" in h["chunk"]["text"] for h in hits)


def test_ingest_missing_pdf_returns_404(api_client: TestClient) -> None:
    resp = api_client.post("/ingest", json={"pdf_path": "does_not_exist.pdf"})
    assert resp.status_code == 404
