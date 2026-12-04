"""Structure-preserving chunker that never slices Markdown table rows in half."""

from __future__ import annotations

import re

from ai_gateway.models import BlockType, DocumentChunk, ParsedBlock

# Matches realistic B2B product SKUs, part IDs, and order numbers (e.g. VALV-4402-INOX, OC-2026-8841)
SKU_PATTERN = re.compile(r"\b[A-Z]{2,}[A-Z0-9]*(?:-[A-Z0-9]+){1,4}\b")


def extract_sku_codes(text: str) -> list[str]:
    """Extract sorted unique uppercase SKU / order identifiers from text."""
    return sorted(set(SKU_PATTERN.findall(text)))


def _split_table_preserving_headers(
    table_markdown: str,
    max_chars: int,
) -> list[str]:
    """Split an oversized Markdown table along row boundaries, repeating the header row."""
    lines = [ln for ln in table_markdown.splitlines() if ln.strip()]
    if len(lines) <= 2 or len(table_markdown) <= max_chars:
        return [table_markdown]

    header_block = "\n".join(lines[:2])
    chunks: list[str] = []
    current_lines = [lines[0], lines[1]]
    current_len = len(header_block)

    for row in lines[2:]:
        row_cost = len(row) + 1
        if current_len + row_cost > max_chars and len(current_lines) > 2:
            chunks.append("\n".join(current_lines))
            current_lines = [lines[0], lines[1], row]
            current_len = len(header_block) + row_cost
        else:
            current_lines.append(row)
            current_len += row_cost

    if len(current_lines) > 2:
        chunks.append("\n".join(current_lines))
    return chunks


def _split_prose(text: str, max_chars: int, overlap_chars: int) -> list[str]:
    """Split long prose along sentence/word boundaries without mid-word clipping."""
    if len(text) <= max_chars:
        return [text]

    parts: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            split_at = max(text.rfind(". ", start, end), text.rfind(" ", start, end))
            if split_at > start + max_chars // 3:
                end = split_at + 1
        piece = text[start:end].strip()
        if piece:
            parts.append(piece)
        if end >= len(text):
            break
        start = max(end - overlap_chars, start + 1)
    return parts


def chunk_blocks(
    blocks: list[ParsedBlock],
    *,
    doc_id: str,
    source_name: str,
    max_chars: int = 900,
    overlap_chars: int = 120,
) -> list[DocumentChunk]:
    """Convert layout-ordered blocks into self-contained DocumentChunk objects."""
    chunks: list[DocumentChunk] = []
    active_section = ""
    prose_buffer: list[str] = []
    prose_page_start: int | None = None
    prose_page_end: int | None = None

    def flush_prose() -> None:
        nonlocal prose_buffer, prose_page_start, prose_page_end
        if not prose_buffer:
            return
        joined = "\n\n".join(prose_buffer)
        prefix = f"[{active_section}]\n" if active_section else ""
        for piece in _split_prose(joined, max_chars=max_chars - len(prefix), overlap_chars=overlap_chars):
            full_text = f"{prefix}{piece}".strip()
            idx = len(chunks) + 1
            chunks.append(
                DocumentChunk(
                    chunk_id=f"{doc_id}::chunk-{idx:03d}",
                    doc_id=doc_id,
                    source_name=source_name,
                    page_start=prose_page_start or 1,
                    page_end=prose_page_end or (prose_page_start or 1),
                    block_type=BlockType.PARAGRAPH,
                    section_title=active_section,
                    text=full_text,
                    sku_codes=extract_sku_codes(full_text),
                )
            )
        prose_buffer = []
        prose_page_start = None
        prose_page_end = None

    for block in blocks:
        if block.block_type == BlockType.HEADING:
            flush_prose()
            active_section = block.text.strip()
            continue

        if block.block_type == BlockType.TABLE:
            flush_prose()
            end_page = int(block.metadata.get("merged_end_page", block.page_number))
            prefix = f"[{active_section}]\n" if active_section else ""
            for table_part in _split_table_preserving_headers(
                block.text, max_chars=max(max_chars - len(prefix), 350)
            ):
                full_text = f"{prefix}{table_part}".strip()
                idx = len(chunks) + 1
                chunks.append(
                    DocumentChunk(
                        chunk_id=f"{doc_id}::chunk-{idx:03d}",
                        doc_id=doc_id,
                        source_name=source_name,
                        page_start=block.page_number,
                        page_end=end_page,
                        block_type=BlockType.TABLE,
                        section_title=active_section,
                        text=full_text,
                        sku_codes=extract_sku_codes(full_text),
                    )
                )
            continue

        # Paragraph accumulation respecting budget
        projected_len = sum(len(p) + 2 for p in prose_buffer) + len(block.text)
        if prose_buffer and projected_len > max_chars:
            flush_prose()
        if prose_page_start is None:
            prose_page_start = block.page_number
        prose_page_end = block.page_number
        prose_buffer.append(block.text)

    flush_prose()
    return chunks
