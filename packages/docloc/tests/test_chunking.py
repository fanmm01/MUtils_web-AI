"""Tests for structure-aware chunking, table handling, and provenance verification."""

from __future__ import annotations

from dataclasses import replace

import pytest

from docloc import (
    Chunker,
    ChunkOptions,
    Locator,
    LocatorKind,
    ParsedBlock,
    ParsedDocument,
    ProvenanceError,
    TableRow,
    build_search_passages,
    chunk_document,
    count_tokens,
    parse_bytes,
    verify_locator,
)


def test_token_budget_preserves_chinese_chars_and_technical_identifiers() -> None:
    assert count_tokens("中文测试") == 4
    assert count_tokens("ERR-404 v1.2.3 src/app.py") == 3

    text = "接口返回 ERR-404 时请检查 src/app.py 配置版本 v1.2.3 并重试。"
    doc = parse_bytes(text.encode("utf-8"), kind="txt")
    chunks = chunk_document(doc, target_tokens=6, overlap_tokens=2)

    assert len(chunks) >= 2
    assert any("ERR-404" in chunk.text for chunk in chunks)
    assert any("src/app.py" in chunk.text for chunk in chunks)
    assert any("v1.2.3" in chunk.text for chunk in chunks)
    for chunk in chunks:
        # Identifiers must never be sliced mid-token.
        assert "ERR-" not in chunk.text or "ERR-404" in chunk.text
        verify_locator(chunk, doc)


@pytest.mark.parametrize("text", ["café", "cafe\u0301", "한국어", "Привет", "नमस्ते", "café-menu"])
def test_token_budget_and_offsets_preserve_unicode_words(text: str) -> None:
    doc = parse_bytes(text.encode(), kind="txt")
    assert count_tokens(text) == 1
    chunks = chunk_document(doc, target_tokens=1, overlap_tokens=0)
    assert [chunk.text for chunk in chunks] == [text]
    assert verify_locator(chunks[0], doc).char_end == len(text)


def test_deterministic_chunk_ids_and_exact_line_char_offsets() -> None:
    md = "# 章节\n\n第一行内容很长很长。\n第二行内容也很长很长。\n第三行收尾内容。\n"
    doc = parse_bytes(md.encode("utf-8"), kind="md")

    first = chunk_document(doc, target_tokens=10, overlap_tokens=2)
    second = chunk_document(doc, target_tokens=10, overlap_tokens=2)
    assert [c.chunk_id for c in first] == [c.chunk_id for c in second]
    assert all(c.document_id is None for c in first)

    scoped = chunk_document(doc, target_tokens=10, overlap_tokens=2, document_id="doc-42")
    assert all(c.document_id == "doc-42" for c in scoped)
    assert scoped[0].chunk_id != first[0].chunk_id

    for chunk in first:
        block = doc.blocks[chunk.block_index]
        assert chunk.locator.char_start is not None
        assert chunk.locator.char_end is not None
        assert block.text[chunk.locator.char_start : chunk.locator.char_end] == chunk.text
        assert chunk.locator.start_line is not None
        assert chunk.locator.end_line is not None
        assert chunk.locator.start_line >= (block.locator.start_line or 1)
        assert chunk.locator.end_line <= (block.locator.end_line or 999)
        verify_locator(chunk, doc)


def test_chunks_never_cross_source_blocks() -> None:
    doc = parse_bytes("# A\n\n第一块。\n\n# B\n\n第二块。\n".encode(), kind="md")
    chunks = chunk_document(doc, target_tokens=500, overlap_tokens=50)
    assert len(chunks) == 4
    assert [c.block_index for c in chunks] == [0, 1, 2, 3]


def test_pdf_toc_dot_leaders_filtered_by_min_word_ratio() -> None:
    toc = "第一章 .............. 12\n第二章 ................... 49\n......"
    body = "技能检定：结果小于等于目标值即成功。"
    doc = ParsedDocument(
        blocks=[
            ParsedBlock(text=toc, locator=Locator(kind=LocatorKind.PDF_PAGE, page=1)),
            ParsedBlock(text=body, locator=Locator(kind=LocatorKind.PDF_PAGE, page=2)),
        ],
        format="pdf",
    )

    filtered = chunk_document(doc, target_tokens=120, overlap_tokens=20, min_word_ratio=0.2)
    assert [c.text for c in filtered] == [body]
    assert filtered[0].locator.page == 2

    kept = chunk_document(doc, target_tokens=120, overlap_tokens=20, min_word_ratio=0.0)
    assert len(kept) == 2


def test_excel_table_row_and_budget_modes_preserve_headers_and_real_ranges() -> None:
    rows = (
        TableRow(row_number=1, cells=("key", "value")),
        TableRow(row_number=2, cells=("host", "127.0.0.1")),
        TableRow(row_number=4, cells=("port", "8080")),
        TableRow(row_number=5, cells=("mode", "prod")),
    )
    block = ParsedBlock(
        text="\n".join(row.text for row in rows),
        locator=Locator(kind=LocatorKind.EXCEL_RANGE, sheet="Cfg", cell_range="A1:B5"),
        heading="Cfg",
        rows=rows,
    )
    doc = ParsedDocument(blocks=[block], format="xlsx")

    # Row mode: 1 data row + header per chunk with exact row ranges.
    row_chunks = chunk_document(doc, target_tokens=50, overlap_tokens=5, table_mode="row")
    assert len(row_chunks) == 3
    assert row_chunks[0].text == "key\tvalue\nhost\t127.0.0.1"
    assert row_chunks[0].locator.cell_range == "A1:B2"
    assert row_chunks[1].text == "key\tvalue\nport\t8080"
    assert row_chunks[1].locator.cell_range == "A1:B1,A4:B4"
    assert row_chunks[2].locator.cell_range == "A1:B1,A5:B5"
    for chunk in row_chunks:
        verify_locator(chunk, doc)

    # Budget mode: pack multiple consecutive rows under token budget while repeating header.
    budget_chunks = chunk_document(doc, target_tokens=7, overlap_tokens=1, table_mode="budget")
    assert len(budget_chunks) == 2
    assert budget_chunks[0].text == "key\tvalue\nhost\t127.0.0.1\nport\t8080"
    assert budget_chunks[0].locator.cell_range == "A1:B2,A4:B4"
    assert budget_chunks[1].text == "key\tvalue\nmode\tprod"
    assert budget_chunks[1].locator.cell_range == "A1:B1,A5:B5"
    for chunk in budget_chunks:
        verify_locator(chunk, doc)
    widened = replace(budget_chunks[0].locator, cell_range="A1:B4")
    with pytest.raises(ProvenanceError):
        verify_locator(replace(budget_chunks[0], locator=widened), doc)

    for update in ({"char_start": 50, "char_end": 90}, {"heading": "another sheet"}):
        altered = replace(budget_chunks[0].locator, **update)
        with pytest.raises(ProvenanceError):
            verify_locator(replace(budget_chunks[0], locator=altered), doc)

    # Oversized single row stays intact (never split mid-row).
    tiny_budget = chunk_document(doc, target_tokens=2, overlap_tokens=0, table_mode="budget")
    assert len(tiny_budget) == 3
    assert tiny_budget[0].text == "key\tvalue\nhost\t127.0.0.1"


def test_verify_locator_rejects_tampered_chunks() -> None:
    doc = parse_bytes("# 标题\n\n原始正文内容。\n".encode(), kind="md")
    chunks = Chunker().split(doc, ChunkOptions(target_tokens=50, overlap_tokens=10))
    body = chunks[1]
    assert verify_locator(body, doc) == body.locator

    with pytest.raises(ProvenanceError):
        verify_locator(replace(body, text="篡改后的正文"), doc)

    with pytest.raises(ProvenanceError):
        verify_locator(replace(body, block_index=99), doc)

    with pytest.raises(ProvenanceError):
        verify_locator(
            replace(body, locator=replace(body.locator, start_line=99, end_line=99)),
            doc,
        )

    with pytest.raises(ProvenanceError):
        verify_locator(
            replace(body, locator=replace(body.locator, kind=LocatorKind.PDF_PAGE, page=1)),
            doc,
        )


def test_search_text_and_build_search_passages() -> None:
    doc = parse_bytes("# 部署说明\n\n启动命令为 `docloc parse`。\n".encode(), kind="md")
    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10)
    assert len(chunks) == 2

    passages = build_search_passages(chunks)
    assert len(passages) == 1
    assert passages[0].text == "启动命令为 `docloc parse`。"
    assert passages[0].search_text() == "部署说明\n启动命令为 `docloc parse`。"
    assert passages[0].search_text(include_heading=False) == passages[0].text


def test_chunk_options_validation() -> None:
    with pytest.raises(ValueError):
        ChunkOptions(target_tokens=0, overlap_tokens=0)
    with pytest.raises(ValueError):
        ChunkOptions(target_tokens=10, overlap_tokens=10)
    with pytest.raises(ValueError):
        ChunkOptions(min_word_ratio=1.5)
    with pytest.raises(ValueError):
        ChunkOptions(table_mode="invalid")  # type: ignore[arg-type]
