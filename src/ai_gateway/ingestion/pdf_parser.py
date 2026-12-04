"""Layout-aware and table-preserving PDF parser built on PyMuPDF."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pymupdf as fitz

from ai_gateway.models import BlockType, ParsedBlock


def _boxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    margin: float = 2.0,
) -> bool:
    """Return True if bounding box `a` significantly overlaps bounding box `b`."""
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0 = max(ax0, bx0 - margin)
    iy0 = max(ay0, by0 - margin)
    ix1 = min(ax1, bx1 + margin)
    iy1 = min(ay1, by1 + margin)
    if ix1 <= ix0 or iy1 <= iy0:
        return False
    inter_area = (ix1 - ix0) * (iy1 - iy0)
    a_area = max((ax1 - ax0) * (ay1 - ay0), 1.0)
    return (inter_area / a_area) > 0.35


def _clean_cell(cell: Any) -> str:
    """Normalize table cell text without introducing multiline breaks."""
    if cell is None:
        return ""
    return " ".join(str(cell).replace("\n", " ").split())


def _rows_to_markdown(rows: list[list[str]]) -> str:
    """Serialize normalized table rows into GitHub-flavored Markdown."""
    if not rows:
        return ""
    header = rows[0]
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(["---"] * len(header)) + " |",
    ]
    for row in rows[1:]:
        padded = row + [""] * max(0, len(header) - len(row))
        lines.append("| " + " | ".join(padded[: len(header)]) + " |")
    return "\n".join(lines)


def _extract_tables(page: fitz.Page) -> tuple[list[ParsedBlock], list[tuple[float, float, float, float]]]:
    """Detect structured tables on a PDF page and return Markdown blocks + bounding boxes."""
    blocks: list[ParsedBlock] = []
    bboxes: list[tuple[float, float, float, float]] = []

    finder = page.find_tables()
    for table in finder.tables:
        raw_rows = table.extract() or []
        cleaned = [[_clean_cell(c) for c in row] for row in raw_rows if any(_clean_cell(c) for c in row)]
        if not cleaned:
            continue
        bbox = tuple(float(v) for v in table.bbox)
        bboxes.append(bbox)  # type: ignore[arg-type]
        blocks.append(
            ParsedBlock(
                page_number=page.number + 1,
                block_type=BlockType.TABLE,
                text=_rows_to_markdown(cleaned),
                column_index=0,
                bbox=bbox,  # type: ignore[arg-type]
                metadata={"headers": cleaned[0], "row_count": len(cleaned)},
            )
        )
    return blocks, bboxes


def _y_overlap(a_y0: float, a_y1: float, b_y0: float, b_y1: float) -> bool:
    """Return True if two vertical intervals overlap meaningfully."""
    return min(a_y1, b_y1) - max(a_y0, b_y0) > 6.0


def _find_two_column_band(
    raw_blocks: list[tuple[float, float, float, float, str, int, int]],
    page_width: float,
) -> tuple[bool, float, float]:
    """Detect vertical span `[col_top, col_bottom]` containing genuinely parallel left/right columns."""
    mid = page_width * 0.5
    lefts: list[tuple[float, float]] = []
    rights: list[tuple[float, float]] = []

    for x0, y0, x1, y1, text, _bno, btype in raw_blocks:
        if btype != 0 or not text.strip():
            continue
        if (x1 - x0) / max(page_width, 1.0) > 0.48:
            continue
        center = (x0 + x1) * 0.5
        if center <= mid:
            lefts.append((float(y0), float(y1)))
        else:
            rights.append((float(y0), float(y1)))

    paired_ys: list[float] = []
    for ly0, ly1 in lefts:
        for ry0, ry1 in rights:
            if _y_overlap(ly0, ly1, ry0, ry1):
                paired_ys.extend([ly0, ly1, ry0, ry1])

    if not paired_ys:
        return False, 0.0, 0.0
    return True, min(paired_ys), max(paired_ys)


def _is_heading(text: str) -> bool:
    """Lightweight check for short section headers."""
    stripped = text.strip()
    if len(stripped) > 85 or "\n" in stripped:
        return False
    return stripped.isupper() or stripped.endswith(":")


def _extract_text_blocks(
    page: fitz.Page,
    table_bboxes: list[tuple[float, float, float, float]],
) -> list[ParsedBlock]:
    """Extract non-table text blocks in true reading order across 1 or 2 columns."""
    raw = page.get_text("blocks")
    page_width = float(page.rect.width)
    mid = page_width * 0.5
    two_col, col_top, col_bottom = _find_two_column_band(raw, page_width)

    full_width_top: list[ParsedBlock] = []
    left_col: list[ParsedBlock] = []
    right_col: list[ParsedBlock] = []
    full_width_bottom: list[ParsedBlock] = []

    for x0, y0, x1, y1, text, _bno, btype in raw:
        if btype != 0:
            continue
        cleaned = " ".join(text.split())
        if not cleaned:
            continue
        bbox = (float(x0), float(y0), float(x1), float(y1))
        if any(_boxes_overlap(bbox, tb) for tb in table_bboxes):
            continue

        b_type = BlockType.HEADING if _is_heading(cleaned) else BlockType.PARAGRAPH
        width_ratio = (x1 - x0) / max(page_width, 1.0)

        if two_col and width_ratio <= 0.48 and y0 >= col_top - 5 and y1 <= col_bottom + 5:
            if (x0 + x1) * 0.5 <= mid:
                left_col.append(
                    ParsedBlock(
                        page_number=page.number + 1,
                        block_type=b_type,
                        text=cleaned,
                        column_index=0,
                        bbox=bbox,
                    )
                )
            else:
                right_col.append(
                    ParsedBlock(
                        page_number=page.number + 1,
                        block_type=b_type,
                        text=cleaned,
                        column_index=1,
                        bbox=bbox,
                    )
                )
        elif two_col and y0 > col_bottom:
            full_width_bottom.append(
                ParsedBlock(
                    page_number=page.number + 1,
                    block_type=b_type,
                    text=cleaned,
                    column_index=0,
                    bbox=bbox,
                )
            )
        else:
            full_width_top.append(
                ParsedBlock(
                    page_number=page.number + 1,
                    block_type=b_type,
                    text=cleaned,
                    column_index=0,
                    bbox=bbox,
                )
            )

    for group in (full_width_top, left_col, right_col, full_width_bottom):
        group.sort(key=lambda b: (b.bbox[1] if b.bbox else 0.0, b.bbox[0] if b.bbox else 0.0))

    return [*full_width_top, *left_col, *right_col, *full_width_bottom]


def _merge_split_page_tables(blocks: list[ParsedBlock]) -> list[ParsedBlock]:
    """Merge consecutive tables split across adjacent pages when column counts/headers match."""
    if not blocks:
        return blocks

    merged: list[ParsedBlock] = []
    for block in blocks:
        if (
            merged
            and block.block_type == BlockType.TABLE
            and merged[-1].block_type == BlockType.TABLE
            and block.page_number == merged[-1].page_number + 1
        ):
            prev_headers = merged[-1].metadata.get("headers", [])
            curr_headers = block.metadata.get("headers", [])
            curr_lines = block.text.splitlines()
            if len(prev_headers) == len(curr_headers) and len(curr_lines) >= 3:
                # Drop repeated header + separator if identical, otherwise keep all data rows
                data_start = 2 if curr_headers == prev_headers else 0
                extra_rows = "\n".join(curr_lines[data_start:])
                if extra_rows:
                    merged[-1] = merged[-1].model_copy(
                        update={
                            "text": merged[-1].text + "\n" + extra_rows,
                            "metadata": {
                                **merged[-1].metadata,
                                "merged_end_page": block.page_number,
                            },
                        }
                    )
                    continue
        merged.append(block)
    return merged


def parse_pdf_file(pdf_path: Path | str) -> tuple[list[ParsedBlock], int]:
    """Parse a PDF into reading-order blocks with intact multi-column text and merged tables."""
    path = Path(pdf_path)
    doc = fitz.open(path)
    try:
        all_blocks: list[ParsedBlock] = []
        for page in doc:
            table_blocks, table_bboxes = _extract_tables(page)
            text_blocks = _extract_text_blocks(page, table_bboxes)

            # Order text blocks (already in left->right reading order) around tables by y-position
            combined: list[ParsedBlock] = []
            text_idx = 0
            table_blocks.sort(key=lambda b: b.bbox[1] if b.bbox else 0.0)
            for tb in table_blocks:
                tb_y = tb.bbox[1] if tb.bbox else 0.0
                while text_idx < len(text_blocks):
                    txt_b = text_blocks[text_idx]
                    txt_y = txt_b.bbox[1] if txt_b.bbox else 0.0
                    if txt_y <= tb_y:
                        combined.append(txt_b)
                        text_idx += 1
                    else:
                        break
                combined.append(tb)
            combined.extend(text_blocks[text_idx:])
            all_blocks.extend(combined)

        return _merge_split_page_tables(all_blocks), len(doc)
    finally:
        doc.close()
