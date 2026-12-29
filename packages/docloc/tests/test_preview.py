"""Tests for reading projections and bounded chunk preview context windows."""

from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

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


def test_csv_preview_exact_row_range_avoids_prefix_and_repeated_header_traps() -> None:
    # 1. Prefix trap: row 2 "a\t10" starts with row 3 "a\t1", and blank line shifts row numbers.
    csv_raw = (
        b"k,v\r\n"
        b"a,10\r\n"
        b"\r\n"
        b"k,v\r\n"  # row 4 duplicates the header right above row 5!
        b"a,1\r\n"  # row 5
        b"a,1\r\n"  # row 6 duplicates row 5 verbatim
    )
    doc = parse_bytes(csv_raw, kind="csv", source_name="trap.csv")
    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10, table_mode="row")
    proj = build_reading_projection(doc)

    # Row 5 (block line 4 because line 3 in source was blank) must highlight lines 1 and 4!
    row5 = next(c for c in chunks if c.locator.cell_range == "A1:B1,A5:B5")
    ctx5 = extract_context_window(proj, row5, before=0, after=0)
    assert ctx5.status == "mapped"
    assert ctx5.cited_ranges == ((1, 1), (4, 4))

    # Row 6 (identical text to row 5) is disambiguated via cell_range -> lines 1 and 5!
    row6 = next(c for c in chunks if c.locator.cell_range == "A1:B1,A6:B6")
    ctx6 = extract_context_window(proj, row6, before=0, after=0)
    assert ctx6.status == "mapped"
    assert ctx6.cited_ranges == ((1, 1), (5, 5))

    # Tampered cell_range pointing at row 2 ("a\t10") must fail honestly.
    bad_range = replace(row5, locator=replace(row5.locator, cell_range="A1:B1,A2:B2"))
    assert locate_chunk_in_projection(bad_range, proj).status == "unavailable"

    # Leading empty cell ("\tval") must NOT collide with col-A ("val").
    lead_doc = parse_bytes(b"c1,c2\nval,\n,val\n", kind="csv", source_name="lead.csv")
    lead_chunks = chunk_document(lead_doc, table_mode="row")
    lead_proj = build_reading_projection(lead_doc)
    assert locate_chunk_in_projection(lead_chunks[1], lead_proj).ranges == ((1, 1), (3, 3))


def test_word_table_preview_avoids_prefix_match_and_flags_duplicate_rows_ambiguous() -> None:
    rows = (
        TableRow(row_number=1, cells=("k", "v")),
        TableRow(row_number=2, cells=("a", "10")),
        TableRow(row_number=3, cells=("a", "1")),
        TableRow(row_number=4, cells=("dup", "x")),
        TableRow(row_number=5, cells=("dup", "x")),
    )
    doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text="\n".join(r.text for r in rows),
                locator=Locator(kind=LocatorKind.WORD_TABLE, table=0),
                rows=rows,
            )
        ],
        format="docx",
    )
    chunks = chunk_document(doc, table_mode="row")
    proj = build_reading_projection(doc)

    # Row 3 ("a\t1") must NOT prefix-match row 2 ("a\t10").
    row3 = next(c for c in chunks if c.text.endswith("\na\t1"))
    m3 = locate_chunk_in_projection(row3, proj)
    assert m3.status == "mapped"
    assert m3.ranges == ((1, 1), (3, 3))

    # Duplicate rows in WORD_TABLE (no cell_range coordinate) must be marked ambiguous.
    dup = next(c for c in chunks if "dup" in c.text)
    assert locate_chunk_in_projection(dup, proj).status == "ambiguous"

    # Unexpected cell_range on non-spreadsheet table chunk must be rejected.
    bad_word = replace(row3, locator=replace(row3.locator, cell_range="A1:B1,A3:B3"))
    assert locate_chunk_in_projection(bad_word, proj).status == "unavailable"


def test_table_preview_rejects_wrong_column_and_noncanonical_cell_ranges() -> None:
    csv_raw = b"k,v\r\na,10\r\n\r\nk,v\r\na,1\r\na,2\r\n"
    doc = parse_bytes(csv_raw, kind="csv", source_name="cols.csv")
    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10, table_mode="row")
    proj = build_reading_projection(doc)
    row5 = next(c for c in chunks if c.locator.cell_range == "A1:B1,A5:B5")

    invalid_ranges: list[str | None] = [
        "Z1:Z1,Z5:Z5",  # wrong columns entirely
        "A1:C1,A5:C5",  # wider than 2-column table
        "A1:A1,A5:A5",  # narrower than 2-column table
        "B1:B1,B5:B5",  # does not start at column A
        "B1:A1,B5:A5",  # reversed columns
        "a1:b1,a5:b5",  # lowercase non-canonical
        "A1,A5",  # single-cell shorthand on 2-column table
        "A01:B01,A05:B05",  # leading zeros
        "A1:B1, A5:B5",  # whitespace inside range list
        "A4:B5",  # starts at repeated mid-table header instead of row 1
        "A5:B5,A1:B1",  # out-of-order ranges
        None,  # missing range on real spreadsheet table
    ]
    for bad in invalid_ranges:
        forged = replace(row5, locator=replace(row5.locator, cell_range=bad))
        assert locate_chunk_in_projection(forged, proj).status == "unavailable", bad

    with pytest.raises(ValueError, match="cell_range must not be blank"):
        replace(row5.locator, cell_range="")

    # Unmerged contiguous range ("A1:B1,A2:B2" instead of "A1:B2") must also fail.
    row2 = next(c for c in chunks if c.locator.cell_range == "A1:B2")
    unmerged = replace(row2, locator=replace(row2.locator, cell_range="A1:B1,A2:B2"))
    assert locate_chunk_in_projection(unmerged, proj).status == "unavailable"

    # Non-consecutive populated data rows ("A1:B2,A6:B6" skipping rows 4-5) must fail.
    non_consec = replace(
        row2,
        text="k\tv\na\t10\na\t2",
        locator=replace(row2.locator, cell_range="A1:B2,A6:B6"),
    )
    assert locate_chunk_in_projection(non_consec, proj).status == "unavailable"


def test_inline_matching_rejects_whitespace_only_and_empty_boundary_lines() -> None:
    doc = ParsedDocument(reading_text="hello\nworld", reading_format="text")
    proj = build_reading_projection(doc)
    for bad_text in (" \n ", "   ", "\t\n\t", " \nworld", "hello\n "):
        chunk = _chunk(bad_text, Locator(kind=LocatorKind.TEXT_LINES))
        assert locate_chunk_in_projection(chunk, proj).status == "unavailable", repr(bad_text)
        hinted = _chunk(
            bad_text,
            Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=2),
        )
        assert locate_chunk_in_projection(hinted, proj).status == "unavailable", repr(bad_text)

    joined_doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text="hello\nworld",
                locator=Locator(kind=LocatorKind.WORD_PARAGRAPH, paragraph=0),
            )
        ],
        format="docx",
    )
    joined_proj = build_reading_projection(joined_doc)
    for bad_text in (" \n ", " \nworld", "hello\n "):
        chunk = _chunk(bad_text, Locator(kind=LocatorKind.WORD_PARAGRAPH, paragraph=0))
        assert locate_chunk_in_projection(chunk, joined_proj).status == "unavailable"

    # An actual blank line before "world" still matches exactly.
    blank_doc = ParsedDocument(reading_text="\nworld", reading_format="text")
    blank_proj = build_reading_projection(blank_doc)
    exact_blank = _chunk(" \nworld", Locator(kind=LocatorKind.TEXT_LINES))
    assert locate_chunk_in_projection(exact_blank, blank_proj).ranges == ((1, 2),)


def test_joined_blocks_strictly_matches_kind_and_all_metadata() -> None:
    doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text="section body",
                locator=Locator(
                    kind=LocatorKind.EPUB_SECTION,
                    page=2,
                    sheet="Main",
                    table=1,
                    paragraph=3,
                    heading="Intro",
                ),
                heading="Intro",
            )
        ],
        format="epub",
    )
    chunk = chunk_document(doc, target_tokens=50, overlap_tokens=5)[0]
    proj = build_reading_projection(doc)
    assert proj.basis == "joined-blocks"
    assert locate_chunk_in_projection(chunk, proj).status == "mapped"

    for update in (
        {"kind": LocatorKind.HELP_TOPIC},
        {"sheet": None},
        {"sheet": "Other"},
        {"page": None},
        {"page": 9},
        {"table": None},
        {"table": 9},
        {"paragraph": None},
        {"paragraph": 9},
        {"heading": None},
        {"heading": "WRONG"},
    ):
        forged = replace(chunk, locator=replace(chunk.locator, **update))
        assert locate_chunk_in_projection(forged, proj).status == "unavailable", update
