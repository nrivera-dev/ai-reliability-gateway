"""Tests proving layout-order preservation, split-table merging, and header repetition."""

from __future__ import annotations

from pathlib import Path

from ai_gateway.ingestion import chunk_blocks, extract_sku_codes, parse_pdf_file
from ai_gateway.models import BlockType


def test_two_column_blocks_preserve_reading_order(sample_pdfs: tuple[Path, Path]) -> None:
    po_pdf, _ = sample_pdfs
    blocks, pages = parse_pdf_file(po_pdf)

    assert pages == 2
    prose_texts = [b.text for b in blocks if b.block_type != BlockType.TABLE]
    joined = "\n".join(prose_texts)

    # Left column must finish before right column begins (never interleaved line-by-line)
    idx_credit = joined.index("CONDICIONES COMERCIALES Y CREDITO")
    idx_discount = joined.index("pronto pago antes de 10 dias")
    idx_delivery = joined.index("ENTREGA EN BODEGA Y PENALIDADES")
    idx_penalty = joined.index("penalidad del 1.5% diario")

    assert idx_credit < idx_discount < idx_delivery < idx_penalty


def test_cross_page_split_table_merges_all_six_items(sample_pdfs: tuple[Path, Path]) -> None:
    po_pdf, _ = sample_pdfs
    blocks, _ = parse_pdf_file(po_pdf)

    table_blocks = [b for b in blocks if b.block_type == BlockType.TABLE]
    assert len(table_blocks) == 1

    merged_table = table_blocks[0].text
    expected_skus = [
        "VALV-4402-INOX",
        "TORN-M8X40-G8",
        "TUBO-PVC-110MM",
        "CEMENT-GRIS-50KG",
        "EMPAQ-EPDM-44",
        "CABLE-THHN-12AWG",
    ]
    for sku in expected_skus:
        assert sku in merged_table


def test_oversized_table_splits_by_row_and_repeats_header(sample_pdfs: tuple[Path, Path]) -> None:
    po_pdf, _ = sample_pdfs
    blocks, _ = parse_pdf_file(po_pdf)
    chunks = chunk_blocks(
        blocks,
        doc_id="oc-split-test",
        source_name=po_pdf.name,
        max_chars=360,
        overlap_chars=40,
    )

    table_chunks = [c for c in chunks if c.block_type == BlockType.TABLE]
    assert len(table_chunks) >= 2
    for chunk in table_chunks:
        assert "| SKU | Descripcion |" in chunk.text
        assert "| --- | --- |" in chunk.text
        # Every table row in the chunk must be syntactically complete
        table_lines = [ln for ln in chunk.text.splitlines() if ln.startswith("|")]
        for ln in table_lines:
            assert ln.endswith("|")


def test_sku_extractor_captures_codes_and_orders() -> None:
    sample = "Orden OC-2026-8841 incluye VALV-4402-INOX y TERM-DIG-STC1000 en bodega."
    codes = extract_sku_codes(sample)
    assert codes == ["OC-2026-8841", "TERM-DIG-STC1000", "VALV-4402-INOX"]
