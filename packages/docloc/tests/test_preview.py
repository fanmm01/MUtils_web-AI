"""Tests for reading projections and bounded chunk preview context windows."""

from __future__ import annotations

import hashlib
from dataclasses import replace

from docloc import (
    Chunk,
    Locator,
    LocatorKind,
    ParsedBlock,
    ParsedDocument,
    TableRow,
    build_reading_projection,
    chunk_document,
    extract_context_window,
    locate_chunk_in_projection,
    parse_bytes,
)


def _chunk(text: str, locator: Locator, *, ordinal: int = 0) -> Chunk:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return Chunk(
        chunk_id=f"c-{ordinal}",
        ordinal=ordinal,
        text=text,
        content_hash=digest,
        locator=locator,
        block_index=0,
    )


def test_markdown_reading_projection_and_context_window() -> None:
    content = (
        "# 指南\n\n"
        "第一段前言。\n\n"
        "第二段包含关键错误码 ERR-404。\n\n"
        "第三段收尾。\n"
    ).encode()
    doc = parse_bytes(content, kind="md", source_name="guide.md")
    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10)
    target = next(chunk for chunk in chunks if "ERR-404" in chunk.text)

    projection = build_reading_projection(doc)
    assert projection.basis == "parser-reading-text"
    assert projection.reading_format == "markdown"

    ctx = extract_context_window(projection, target, before=2, after=2)
    assert ctx.status == "mapped"
    assert ctx.cited_ranges == ((5, 5),)
    assert len(ctx.windows) == 1
    cited_lines = [line for line in ctx.windows[0].lines if line.cited]
    assert [line.line for line in cited_lines] == [5]
    assert "ERR-404" in cited_lines[0].text
    assert ctx.to_dict()["status"] == "mapped"


def test_repeated_text_disambiguated_by_locator_or_marked_ambiguous() -> None:
    content = "# 第一节\n\n重复段落\n\n# 第二节\n\n重复段落\n".encode()
    doc = parse_bytes(content, kind="md")
    projection = build_reading_projection(doc)

    no_hint = _chunk("重复段落", Locator(kind=LocatorKind.MARKDOWN_LINES))
    assert locate_chunk_in_projection(no_hint, projection).status == "ambiguous"

    with_hint = _chunk(
        "重复段落",
        Locator(kind=LocatorKind.MARKDOWN_LINES, start_line=7, end_line=7),
    )
    match = locate_chunk_in_projection(with_hint, projection)
    assert match.status == "mapped"
    assert match.ranges == ((7, 7),)


def test_source_line_takes_precedence_over_another_lines_exact_match() -> None:
    doc = parse_bytes(b"needle needle bigger\n\nneedle\n", kind="txt")
    first = chunk_document(doc, target_tokens=1, overlap_tokens=0)[0]
    projection = build_reading_projection(doc)
    ctx = extract_context_window(projection, first, before=0, after=0)

    assert ctx.cited_ranges == ((1, 1),)
    assert ctx.windows[0].lines[0].text == "needle needle bigger"
    misplaced = replace(first, locator=replace(first.locator, start_line=2, end_line=2))
    assert locate_chunk_in_projection(misplaced, projection).status == "unavailable"


def test_inline_partial_line_match_and_disambiguation() -> None:
    doc = ParsedDocument(
        reading_text="第一句尾片段\n下一行完整\n末行后还有说明\n分隔\n第一句尾片段\n下一行完整\n末行后还有说明",
        reading_format="text",
    )
    projection = build_reading_projection(doc)
    excerpt = "句尾片段\n下一行完整\n末行"

    ambiguous = _chunk(excerpt, Locator(kind=LocatorKind.TEXT_LINES))
    assert locate_chunk_in_projection(ambiguous, projection).status == "ambiguous"

    hinted = replace(
        ambiguous,
        locator=Locator(kind=LocatorKind.TEXT_LINES, start_line=5, end_line=7),
    )
    match = locate_chunk_in_projection(hinted, projection)
    assert match.status == "mapped"
    assert match.ranges == ((5, 7),)


def test_table_chunk_maps_header_and_distant_row_separately() -> None:
    rows = (
        TableRow(row_number=1, cells=("key", "value")),
        TableRow(row_number=2, cells=("alpha", "1")),
        TableRow(row_number=3, cells=("beta", "2")),
        TableRow(row_number=4, cells=("gamma", "3")),
    )
    table_text = "\n".join(row.text for row in rows)
    doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text=table_text,
                locator=Locator(
                    kind=LocatorKind.EXCEL_RANGE,
                    sheet="Config",
                    cell_range="A1:B4",
                    heading="Config",
                ),
                heading="Config",
                rows=rows,
            )
        ],
        format="xlsx",
    )
    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10, table_mode="row")
    gamma_chunk = next(chunk for chunk in chunks if "gamma" in chunk.text)

    projection = build_reading_projection(doc)
    assert projection.basis == "joined-blocks"
    match = locate_chunk_in_projection(gamma_chunk, projection)
    assert match.status == "mapped"
    assert match.ranges == ((1, 1), (4, 4))

    ctx = extract_context_window(projection, gamma_chunk, before=0, after=0)
    assert ctx.status == "mapped"
    assert len(ctx.windows) == 2
    assert ctx.windows[0].lines[0].text == "key\tvalue"
    assert ctx.windows[1].lines[0].text == "gamma\t3"


def test_context_window_truncates_on_max_lines_and_max_bytes() -> None:
    lines = "\n".join(f"line-{i:02d} content" for i in range(1, 31))
    doc = ParsedDocument(reading_text=lines, reading_format="text")
    projection = build_reading_projection(doc)
    target = _chunk(
        "line-15 content",
        Locator(kind=LocatorKind.TEXT_LINES, start_line=15, end_line=15),
    )

    ctx_lines = extract_context_window(projection, target, before=10, after=10, max_lines=5)
    assert ctx_lines.truncated is True
    assert sum(len(win.lines) for win in ctx_lines.windows) == 5

    ctx_bytes = extract_context_window(projection, target, before=5, after=5, max_bytes=35)
    assert ctx_bytes.truncated is True
    total_bytes = sum(
        len(line.text.encode("utf-8")) for win in ctx_bytes.windows for line in win.lines
    )
    assert total_bytes <= 35


def test_excel_preview_stays_in_source_sheet_with_adjacent_duplicate_sheet() -> None:
    from docloc import verify_locator

    sheet1_rows = (
        TableRow(row_number=1, cells=("key", "value")),
        TableRow(row_number=2, cells=("other", "0")),
        TableRow(row_number=3, cells=("shared", "42")),
    )
    sheet2_rows = (
        TableRow(row_number=1, cells=("key", "value")),
        TableRow(row_number=2, cells=("shared", "42")),
    )
    doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text="\n".join(row.text for row in sheet1_rows),
                locator=Locator(
                    kind=LocatorKind.EXCEL_RANGE,
                    sheet="Sheet1",
                    cell_range="A1:B3",
                    heading="Sheet1",
                ),
                heading="Sheet1",
                rows=sheet1_rows,
            ),
            ParsedBlock(
                text="\n".join(row.text for row in sheet2_rows),
                locator=Locator(
                    kind=LocatorKind.EXCEL_RANGE,
                    sheet="Sheet2",
                    cell_range="A1:B2",
                    heading="Sheet2",
                ),
                heading="Sheet2",
                rows=sheet2_rows,
            ),
        ],
        format="xlsx",
    )
    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10, table_mode="row")
    sheet1_target = next(
        chunk for chunk in chunks if chunk.locator.sheet == "Sheet1" and "shared" in chunk.text
    )
    sheet2_target = next(
        chunk for chunk in chunks if chunk.locator.sheet == "Sheet2" and "shared" in chunk.text
    )

    verified = verify_locator(sheet1_target, doc)
    assert verified.sheet == "Sheet1"
    assert verified.cell_range == "A1:B1,A3:B3"

    projection = build_reading_projection(doc)
    ctx1 = extract_context_window(projection, sheet1_target, before=0, after=0)
    assert ctx1.status == "mapped"
    assert ctx1.cited_ranges == ((1, 1), (3, 3))
    assert [win.lines[0].text for win in ctx1.windows] == ["key\tvalue", "shared\t42"]

    ctx2 = extract_context_window(projection, sheet2_target, before=0, after=0)
    assert ctx2.status == "mapped"
    assert ctx2.cited_ranges == ((5, 6),)

    wrong_sheet = replace(
        sheet1_target,
        locator=replace(sheet1_target.locator, sheet="Sheet2"),
    )
    assert locate_chunk_in_projection(wrong_sheet, projection).status == "unavailable"
