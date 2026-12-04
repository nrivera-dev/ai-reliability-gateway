"""Tests for BM25 + Vector Reciprocal Rank Fusion and SQLite persistence."""

from __future__ import annotations

from pathlib import Path

from ai_gateway.retrieval.hybrid_store import HybridStore


def test_hybrid_rrf_retrieves_exact_sku_and_unit_at_rank_1(populated_store: HybridStore) -> None:
    hits = populated_store.search("VALV-4402-INOX precio unitario", top_k=3, mode="hybrid")
    assert len(hits) >= 1
    assert "VALV-4402-INOX" in hits[0].chunk.text
    assert "$184.000" in hits[0].chunk.text
    assert hits[0].bm25_rank == 1


def test_hybrid_rrf_handles_mixed_b2b_units_and_technical_specs(populated_store: HybridStore) -> None:
    hits_cement = populated_store.search("CEMENT-GRIS-50KG bulto x 50 kg", top_k=2, mode="hybrid")
    assert hits_cement
    assert "bulto x 50 kg" in hits_cement[0].chunk.text

    hits_comp = populated_store.search("COMP-R410A-3HP presion torque", top_k=2, mode="hybrid")
    assert hits_comp
    assert "28 Nm" in hits_comp[0].chunk.text


def test_sqlite_persistence_reloads_chunks_and_vectors(tmp_path: Path, populated_store: HybridStore) -> None:
    expected_count = populated_store.chunk_count
    assert expected_count >= 4

    reloaded = HybridStore(db_path=populated_store.db_path)
    assert reloaded.chunk_count == expected_count

    hits = reloaded.search("TERM-DIG-STC1000", top_k=1, mode="hybrid")
    assert hits
    assert "TERM-DIG-STC1000" in hits[0].chunk.text
