"""Comprehensive tests for extended pure-Python parsers (zero LibreOffice)."""

from __future__ import annotations

import builtins
import importlib.util
import io
import math
import struct
from dataclasses import replace

import pytest

from docloc import (
    ErrorCode,
    LocatorKind,
    ParseError,
    ParserRegistry,
    build_reading_projection,
    chunk_document,
    extract_context_window,
    locate_chunk_in_projection,
    parse_bytes,
    verify_locator,
)

# ---------------------------------------------------------------------------
# Pure-Python minimal OLE2 (CFBF v3, 512-byte sectors) container builder
# ---------------------------------------------------------------------------

_ENDOFCHAIN = 0xFFFFFFFE
_FREESECT = 0xFFFFFFFF
_FATSECT = 0xFFFFFFFD
_NOSTREAM = 0xFFFFFFFF


def _build_ole2(streams: dict[str, bytes]) -> bytes:
    """Build a valid OLE2 compound binary file with regular (>=4096B) streams."""
    sector_size = 512
    # Pad every stream to >= 4096 bytes so readers use the regular FAT (no mini-stream needed).
    padded: list[tuple[str, bytes, int]] = []
    for name, payload in streams.items():
        orig_len = len(payload)
        stored = payload if len(payload) >= 4096 else payload + b"\x00" * (4096 - len(payload))
        rem = len(stored) % sector_size
        if rem:
            stored += b"\x00" * (sector_size - rem)
        padded.append((name, stored, orig_len))

    # Layout:
    #   sector 0: directory sector (fits up to 4 entries: Root + up to 3 streams)
    #   sectors 1..K: stream data sectors
    #   sectors K+1..: FAT sector(s)
    data_sectors: list[bytes] = []
    stream_meta: list[tuple[str, int, int]] = []
    fat_entries: list[int] = [_ENDOFCHAIN]  # sector 0 = directory

    for name, stored, orig_len in padded:
        start_sec = len(fat_entries)
        n_sec = len(stored) // sector_size
        for i in range(n_sec):
            chunk = stored[i * sector_size : (i + 1) * sector_size]
            data_sectors.append(chunk)
            fat_entries.append(start_sec + i + 1 if i + 1 < n_sec else _ENDOFCHAIN)
        stream_meta.append((name, start_sec, orig_len))

    # Reserve FAT sectors (128 uint32 entries per 512B sector).
    fat_sec_count = 1
    while math.ceil((len(fat_entries) + fat_sec_count) / 128) > fat_sec_count:
        fat_sec_count += 1
    fat_start = len(fat_entries)
    for _ in range(fat_sec_count):
        fat_entries.append(_FATSECT)
    while len(fat_entries) < fat_sec_count * 128:
        fat_entries.append(_FREESECT)

    fat_bytes = struct.pack(f"<{len(fat_entries)}I", *fat_entries)

    def dir_entry(
        name: str,
        obj_type: int,
        start_sec: int,
        size: int,
        *,
        left: int = _NOSTREAM,
        right: int = _NOSTREAM,
        child: int = _NOSTREAM,
        color: int = 1,
    ) -> bytes:
        utf16 = (name + "\x00").encode("utf-16-le")
        raw_name = utf16.ljust(64, b"\x00")
        return struct.pack(
            "<64sHBBIII16sIQQIIQ",
            raw_name,
            len(utf16),
            obj_type,
            color,
            left,
            right,
            child,
            b"\x00" * 16,
            0,
            0,
            0,
            start_sec,
            size,
            0,
        )[:128]

    # Build simple sorted chain inside directory (Root=0, child=1, right links).
    entries = [
        dir_entry("Root Entry", 5, _ENDOFCHAIN, 0, child=1 if stream_meta else _NOSTREAM)
    ]
    for idx, (name, start_sec, orig_len) in enumerate(stream_meta, start=1):
        right = idx + 1 if idx < len(stream_meta) else _NOSTREAM
        # Keep stored size >= 4096 in directory entry so olefile reads via regular FAT.
        dir_size = max(orig_len, 4096)
        entries.append(dir_entry(name, 2, start_sec, dir_size, right=right))
    while len(entries) < 4:
        entries.append(b"\x00" * 128)
    dir_sector = b"".join(entries)

    difat = [fat_start + i for i in range(fat_sec_count)] + [_FREESECT] * (109 - fat_sec_count)
    header = struct.pack(
        "<8s16sHHHHHHIIIIIIIIII",
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
        b"\x00" * 16,
        0x003E,  # minor version
        0x0003,  # major version 3
        0xFFFE,  # little-endian
        9,  # 512-byte sectors
        6,  # 64-byte mini sectors
        0,
        0,
        0,
        fat_sec_count,
        0,  # first directory sector
        0,
        0x1000,  # mini stream cutoff = 4096
        _ENDOFCHAIN,  # first mini FAT sector
        0,
        _ENDOFCHAIN,  # first DIFAT sector
        0,
    ) + struct.pack("<109I", *difat)
    assert len(header) == 512
    return header + dir_sector + b"".join(data_sectors) + fat_bytes


def _build_word97_doc(
    pieces: list[tuple[str, bool]],
    *,
    w_ident: int = 0xA5EC,
    encrypted: bool = False,
    use_1table: bool = True,
    with_prc: bool = False,
    truncate_clx: bool = False,
) -> bytes:
    """Build a valid Word 97-2003 binary .doc OLE2 payload with FIB + Clx/PlcPcd."""
    wd = bytearray(0x400)
    struct.pack_into("<H", wd, 0x0000, w_ident)
    struct.pack_into("<H", wd, 0x0002, 0x00C1)  # nFib Word 97
    flags = (0x0100 if encrypted else 0) | (0x0200 if use_1table else 0)
    struct.pack_into("<H", wd, 0x000A, flags)

    csw = 14
    cslw = 22
    cb_rg_fc_lcb = 93
    struct.pack_into("<H", wd, 0x0020, csw)
    cslw_pos = 0x0022 + 2 * csw
    struct.pack_into("<H", wd, cslw_pos, cslw)
    cb_pos = cslw_pos + 2 + 4 * cslw
    struct.pack_into("<H", wd, cb_pos, cb_rg_fc_lcb)

    cps = [0]
    pcds: list[bytes] = []
    text_offset = 0x400
    for text, compressed in pieces:
        if compressed:
            encoded = text.encode("cp1252")
            fc_raw = (text_offset * 2) | 0x40000000
        else:
            if text_offset % 2 == 1:
                wd.append(0)
                text_offset += 1
            encoded = text.encode("utf-16-le")
            fc_raw = text_offset
        wd.extend(encoded)
        text_offset += len(encoded)
        cps.append(cps[-1] + len(text))
        pcds.append(struct.pack("<HIH", 0, fc_raw, 0))

    total_chars = cps[-1]
    struct.pack_into("<I", wd, cslw_pos + 2 + 3 * 4, total_chars)  # ccpText

    plc = struct.pack(f"<{len(cps)}I", *cps) + b"".join(pcds)
    clx = bytearray()
    if with_prc:
        clx.extend(struct.pack("<BH", 0x01, 2) + b"\x00\x00")
    clx.extend(struct.pack("<BI", 0x02, len(plc)) + plc)

    fc_clx = 16
    lcb_clx = len(clx) if not truncate_clx else 3
    tbl = b"\x00" * fc_clx + bytes(clx)
    struct.pack_into("<II", wd, cb_pos + 2 + 33 * 8, fc_clx, lcb_clx)

    table_stream_name = "1Table" if use_1table else "0Table"
    return _build_ole2({"WordDocument": bytes(wd), table_stream_name: tbl})


def _biff_rec(rec_id: int, payload: bytes) -> bytes:
    return struct.pack("<HH", rec_id, len(payload)) + payload


def _build_minimal_biff8_xls(sheet_name: str, rows: list[tuple[int, list[str | float]]]) -> bytes:
    """Build a minimal valid BIFF8 Excel 97-2003 (.xls) workbook readable by xlrd."""
    # BOF (workbook globals): version=0x0600, type=0x0005
    globals_bof = _biff_rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0005, 0, 0, 0, 0x0600))
    codepage = _biff_rec(0x0042, struct.pack("<H", 0x04B0))  # UTF-16LE
    datemode = _biff_rec(0x0022, struct.pack("<H", 0))

    name_bytes = sheet_name.encode("utf-16-le")
    # Placeholder BOUNDSHEET (offset patched after global length is known).
    bs_payload_prefix = struct.pack("<IBBBB", 0, 0, 0, len(sheet_name), 1) + name_bytes
    boundsheet_len = 4 + len(bs_payload_prefix)
    eof = _biff_rec(0x000A, b"")

    sheet_offset = len(globals_bof) + len(codepage) + len(datemode) + boundsheet_len + len(eof)
    boundsheet = _biff_rec(
        0x0085, struct.pack("<IBBBB", sheet_offset, 0, 0, len(sheet_name), 1) + name_bytes
    )

    sheet_recs = [
        _biff_rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0010, 0, 0, 0, 0x0600)),
    ]
    for row_idx, cells in rows:
        for col_idx, val in enumerate(cells):
            if isinstance(val, int | float):
                rec = struct.pack("<HHHd", row_idx, col_idx, 0, float(val))
                sheet_recs.append(_biff_rec(0x0203, rec))
            elif val != "":
                u16 = val.encode("utf-16-le")
                sheet_recs.append(
                    _biff_rec(
                        0x0204,  # LABEL (BIFF8 Unicode string)
                        struct.pack("<HHHHB", row_idx, col_idx, 0, len(val), 1) + u16,
                    )
                )
    sheet_recs.append(eof)
    workbook_stream = globals_bof + codepage + datemode + boundsheet + eof + b"".join(sheet_recs)
    return _build_ole2({"Workbook": workbook_stream})


# ---------------------------------------------------------------------------
# Capabilities & out-of-the-box dependency presence
# ---------------------------------------------------------------------------


def test_all_13_extensions_available_by_default() -> None:
    caps = {cap.kind: cap for cap in ParserRegistry().capabilities()}
    expected = {
        "md",
        "markdown",
        "txt",
        "docx",
        "doc",
        "xlsx",
        "xls",
        "csv",
        "tsv",
        "pptx",
        "html",
        "htm",
        "pdf",
    }
    assert expected <= set(caps)
    assert all(cap.available for cap in caps.values()), caps


# ---------------------------------------------------------------------------
# CSV / TSV
# ---------------------------------------------------------------------------


def test_csv_and_tsv_preserve_true_rows_multiline_cells_and_gb18030() -> None:
    raw_csv = (
        "错误码,说明\r\n"
        "\r\n"
        "ERR-404,\"第一行\n第二行\"\r\n"
        "ERR-500,服务异常\r\n"
    ).encode("gb18030")
    doc = parse_bytes(raw_csv, kind="csv", source_name="errors.csv")
    assert doc.format == "csv"
    assert len(doc.blocks) == 1
    block = doc.blocks[0]
    assert block.locator.kind == LocatorKind.EXCEL_RANGE
    assert block.locator.sheet == "errors"
    assert block.rows is not None
    assert [row.row_number for row in block.rows] == [1, 3, 5]
    assert block.rows[1].cells == ("ERR-404", "第一行 第二行")

    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10, table_mode="row")
    assert len(chunks) == 2
    assert chunks[0].locator.format_label() == "errors!A1:B1,A3:B3"
    assert chunks[1].locator.format_label() == "errors!A1:B1,A5:B5"
    for chunk in chunks:
        verify_locator(chunk, doc)

    tsv = b"\xef\xbb\xbfkey\tval\nalpha\t1\n"
    tsv_doc = parse_bytes(tsv, kind="tsv", source_name="kv.tsv")
    assert tsv_doc.format == "tsv"
    assert tsv_doc.blocks[0].rows is not None
    assert tsv_doc.blocks[0].rows[1].cells == ("alpha", "1")


# ---------------------------------------------------------------------------
# HTML / HTM
# ---------------------------------------------------------------------------


def test_html_parses_headings_paragraphs_pre_and_non_duplicated_tables() -> None:
    html = (
        "<!doctype html><html><head>"
        "<meta charset='utf-8'><title>系统手册</title>"
        "<style>.hidden{display:none}</style>"
        "<script>console.log('ignore me')</script>"
        "</head><body>"
        "<h1>第一章 部署</h1>"
        "<p>服务异常时先核对 ERR-404 日志。</p>"
        "<ul><li>检查端口占用</li><li><p>嵌套段落不重复</p></li></ul>"
        "<pre>line1\nline2</pre>"
        "<table>"
        "<tr><th>节点</th><th>状态</th></tr>"
        "<tr><td>node-a</td><td><table><tr><td>inner</td></tr></table></td></tr>"
        "<tr><td>node-b</td><td>ok</td></tr>"
        "</table>"
        "</body></html>"
    ).encode()
    doc = parse_bytes(html, kind="htm", source_name="guide.htm")
    assert doc.format == "htm"
    full_text = "\n".join(b.text for b in doc.blocks)
    assert "ignore me" not in full_text
    assert "display:none" not in full_text
    assert full_text.count("嵌套段落不重复") == 1

    table_blocks = [b for b in doc.blocks if b.locator.kind == LocatorKind.HTML_TABLE]
    assert len(table_blocks) == 1
    assert table_blocks[0].locator.format_label() == "Table 1"
    assert table_blocks[0].heading == "第一章 部署"
    assert table_blocks[0].rows is not None and len(table_blocks[0].rows) == 3

    chunks = chunk_document(doc, target_tokens=80, overlap_tokens=10, table_mode="row")
    for chunk in chunks:
        verify_locator(chunk, doc)


# ---------------------------------------------------------------------------
# PPTX
# ---------------------------------------------------------------------------


def test_pptx_slides_tables_notes_and_preview_isolation() -> None:
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    assert s1.shapes.title is not None
    s1.shapes.title.text = "架构概览"
    s1.placeholders[1].text = "核心错误码 ERR-404"
    tbl = s1.shapes.add_table(3, 2, Inches(1), Inches(2), Inches(4), Inches(2)).table
    tbl.cell(0, 0).text, tbl.cell(0, 1).text = "模块", "负责人"
    tbl.cell(1, 0).text, tbl.cell(1, 1).text = "解析器", "张三"
    tbl.cell(2, 0).text, tbl.cell(2, 1).text = "检索器", "李四"
    s1.notes_slide.notes_text_frame.text = "第一页演讲备注"

    s2 = prs.slides.add_slide(prs.slide_layouts[1])
    assert s2.shapes.title is not None
    s2.shapes.title.text = "对比页"
    tbl2 = s2.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1.5)).table
    tbl2.cell(0, 0).text, tbl2.cell(0, 1).text = "模块", "负责人"
    tbl2.cell(1, 0).text, tbl2.cell(1, 1).text = "检索器", "李四"

    buf = io.BytesIO()
    prs.save(buf)
    doc = parse_bytes(buf.getvalue(), kind="pptx", source_name="deck.pptx")
    assert doc.format == "pptx"
    assert any(b.locator.kind == LocatorKind.SLIDE_PAGE and b.locator.page == 1 for b in doc.blocks)
    slide1_table = next(
        b for b in doc.blocks if b.locator.kind == LocatorKind.SLIDE_TABLE and b.locator.page == 1
    )
    assert slide1_table.locator.format_label() == "Slide 1 Table 1"
    assert any("第一页演讲备注" in b.text for b in doc.blocks)

    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10, table_mode="row")
    for chunk in chunks:
        verify_locator(chunk, doc)

    # Slide 1 row ("检索器\t李四") must NOT highlight Slide 2's adjacent duplicate!
    s1_row = next(
        c
        for c in chunks
        if c.locator.kind == LocatorKind.SLIDE_TABLE
        and c.locator.page == 1
        and "检索器" in c.text
    )
    proj = build_reading_projection(doc)
    ctx = extract_context_window(proj, s1_row, before=0, after=0)
    assert ctx.status == "mapped"
    assert len(ctx.cited_ranges) == 2

    tampered = replace(s1_row, locator=replace(s1_row.locator, page=2))
    assert locate_chunk_in_projection(tampered, proj).status == "unavailable"

    # Encrypted OLE2 container & corrupt bytes fail honestly.
    with pytest.raises(ParseError) as enc:
        parse_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64, kind="pptx")
    assert enc.value.code == ErrorCode.ENCRYPTED_DOCUMENT

    with pytest.raises(ParseError) as bad:
        parse_bytes(b"not a pptx", kind="pptx")
    assert bad.value.code == ErrorCode.CORRUPT_DOCUMENT


# ---------------------------------------------------------------------------
# XLS (legacy binary Excel 97-2003 via xlrd)
# ---------------------------------------------------------------------------


def test_xls_biff8_parsing_and_renamed_xlsx_fallback() -> None:
    xls_bytes = _build_minimal_biff8_xls(
        "配置表",
        [
            (0, ["键名", "数值"]),
            (2, ["ERR-404", 404.0]),
            (3, ["ratio", 1.5]),
        ],
    )
    doc = parse_bytes(xls_bytes, kind="xls", source_name="legacy.xls")
    assert doc.format == "xls"
    assert len(doc.blocks) == 1
    blk = doc.blocks[0]
    assert blk.locator.sheet == "配置表"
    assert blk.rows is not None
    assert [r.row_number for r in blk.rows] == [1, 3, 4]
    assert blk.rows[1].cells == ("ERR-404", "404")
    assert blk.rows[2].cells == ("ratio", "1.5")

    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10, table_mode="row")
    assert chunks[0].locator.format_label() == "配置表!A1:B1,A3:B3"
    for chunk in chunks:
        verify_locator(chunk, doc)

    # Renamed .xlsx with .xls extension falls back cleanly with honest diagnostic.
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "S1"
    ws.append(["k", "v"])
    ws.append(["a", "1"])
    xbuf = io.BytesIO()
    wb.save(xbuf)
    disguised = parse_bytes(xbuf.getvalue(), kind="xls", source_name="fake.xls")
    assert disguised.format == "xls"
    assert any("OOXML .xlsx" in d for d in disguised.diagnostics)

    with pytest.raises(ParseError) as bad:
        parse_bytes(b"garbage", kind="xls")
    assert bad.value.code == ErrorCode.CORRUPT_DOCUMENT


# ---------------------------------------------------------------------------
# DOC (pure-Python olefile MS-DOC binary + disguised docx/html/rtf, zero LibreOffice)
# ---------------------------------------------------------------------------


def test_doc_binary_word97_compressed_unicode_fields_and_tables() -> None:
    payload = _build_word97_doc(
        [
            ("Intro ERR-404 ", True),  # CP1252 compressed 1-byte piece
            (
                "中文标题\r"
                "链接：\x13 HYPERLINK \"https://example.com\" \x14官方文档\x15 正常显示\r"
                "列A\x07列B\x07\x07"
                "宕机\x07服务崩溃\x07\x07"
                "尾段说明\r",
                False,  # UTF-16LE 2-byte piece
            ),
        ],
        use_1table=True,
        with_prc=True,
    )
    doc = parse_bytes(payload, kind="doc", source_name="spec.doc")
    assert doc.format == "doc"
    assert len(doc.blocks) == 4
    assert doc.blocks[0].locator.kind == LocatorKind.WORD_PARAGRAPH
    assert doc.blocks[0].text == "Intro ERR-404 中文标题"
    assert doc.blocks[1].text == "链接：官方文档 正常显示"
    assert "HYPERLINK" not in doc.blocks[1].text
    assert doc.blocks[2].locator.kind == LocatorKind.WORD_TABLE
    assert doc.blocks[2].rows is not None
    assert doc.blocks[2].rows[0].cells == ("列A", "列B")
    assert doc.blocks[2].rows[1].cells == ("宕机", "服务崩溃")
    assert doc.blocks[3].text == "尾段说明"

    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10, table_mode="row")
    for chunk in chunks:
        verify_locator(chunk, doc)

    # Also verify 0Table selection works identically.
    doc0 = parse_bytes(
        _build_word97_doc([("零表测试\r", False)], use_1table=False),
        kind="doc",
    )
    assert doc0.blocks[0].text == "零表测试"


def test_doc_disguised_formats_and_honest_errors() -> None:
    # 1. Renamed .docx
    from docx import Document

    d = Document()
    d.add_paragraph("伪装成 doc 的 docx")
    dbuf = io.BytesIO()
    d.save(dbuf)
    as_docx = parse_bytes(dbuf.getvalue(), kind="doc", source_name="renamed.doc")
    assert as_docx.format == "doc"
    assert as_docx.blocks[0].text == "伪装成 doc 的 docx"
    assert any("OOXML .docx" in msg for msg in as_docx.diagnostics)

    # 2. Disguised HTML .doc
    html_doc = parse_bytes(
        b"<html><body><h1>\xe5\xaf\xbc\xe5\x87\xba</h1><p>\xe6\xad\xa3\xe6\x96\x87</p></body></html>",
        kind="doc",
        source_name="export.doc",
    )
    assert html_doc.format == "doc"
    assert [b.text for b in html_doc.blocks] == ["导出", "正文"]
    assert any("HTML" in msg for msg in html_doc.diagnostics)

    # 3. Disguised RTF .doc via built-in RTF parser
    rtf = rb"{\rtf1\ansi First line\par Second line\par}"
    rtf_doc = parse_bytes(rtf, kind="doc", source_name="legacy_rtf.doc")
    assert rtf_doc.format == "doc"
    assert [b.text for b in rtf_doc.blocks] == ["First line", "Second line"]
    assert any("RTF" in msg for msg in rtf_doc.diagnostics)

    # 4. Encrypted binary .doc
    enc_doc = _build_word97_doc([("secret\r", True)], encrypted=True)
    with pytest.raises(ParseError) as enc:
        parse_bytes(enc_doc, kind="doc")
    assert enc.value.code == ErrorCode.ENCRYPTED_DOCUMENT

    # 5. Word 95 legacy signature
    w95_doc = _build_word97_doc([("old\r", True)], w_ident=0xA5DC)
    with pytest.raises(ParseError) as old:
        parse_bytes(w95_doc, kind="doc")
    assert old.value.code == ErrorCode.UNSUPPORTED_FORMAT

    # 6. Truncated Clx piece table
    bad_clx = _build_word97_doc([("hello\r", True)], truncate_clx=True)
    with pytest.raises(ParseError) as clx_err:
        parse_bytes(bad_clx, kind="doc")
    assert clx_err.value.code == ErrorCode.CORRUPT_DOCUMENT

    # 7. Unrecognized random bytes
    with pytest.raises(ParseError) as raw_err:
        parse_bytes(b"plain garbage not a doc", kind="doc")
    assert raw_err.value.code == ErrorCode.CORRUPT_DOCUMENT


def test_new_parsers_report_missing_deps_honestly(monkeypatch: pytest.MonkeyPatch) -> None:
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None):
        if name in {"pptx", "bs4", "xlrd", "olefile"}:
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    caps = {c.kind: c for c in ParserRegistry().capabilities()}
    for kind in ("pptx", "html", "htm", "xls", "doc"):
        assert caps[kind].available is False
    assert caps["csv"].available is True
    assert caps["tsv"].available is True

    real_import = builtins.__import__

    def fake_import(name: str, globals=None, locals=None, fromlist=(), level=0):
        if name.split(".", 1)[0] in {"pptx", "bs4", "xlrd", "olefile"}:
            raise ImportError(name)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    for kind, sample in (
        ("pptx", b"PK\x03\x04"),
        ("html", b"<p>a</p>"),
        ("xls", b"\xd0\xcf\x11\xe0"),
        ("doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
    ):
        with pytest.raises(ParseError) as exc:
            parse_bytes(sample, kind=kind)
        assert exc.value.code == ErrorCode.PARSER_UNAVAILABLE
    assert caps["rtf"].available is True


def _build_word97_doc_with_papx(
    paragraphs: list[tuple[str, bool, bytes]],
    *,
    data_stream: bytes | None = None,
) -> bytes:
    """Build a Word 97-2003 .doc with authentic PlcfBtePapx + 512-byte PapxFkp pages."""
    wd = bytearray(0x400)
    struct.pack_into("<H", wd, 0x0000, 0xA5EC)
    struct.pack_into("<H", wd, 0x0002, 0x00C1)
    struct.pack_into("<H", wd, 0x000A, 0x0200)  # 1Table

    csw, cslw, cb_rg_fc_lcb = 14, 22, 93
    struct.pack_into("<H", wd, 0x0020, csw)
    cslw_pos = 0x0022 + 2 * csw
    struct.pack_into("<H", wd, cslw_pos, cslw)
    cb_pos = cslw_pos + 2 + 4 * cslw
    struct.pack_into("<H", wd, cb_pos, cb_rg_fc_lcb)

    cps = [0]
    pcds: list[bytes] = []
    para_fcs: list[tuple[int, int, bytes]] = []
    text_offset = 0x400
    for text, compressed, prls in paragraphs:
        if compressed:
            encoded = text.encode("cp1252")
            fc_start = text_offset
            fc_raw = (text_offset * 2) | 0x40000000
        else:
            if text_offset % 2 == 1:
                wd.append(0)
                text_offset += 1
            encoded = text.encode("utf-16-le")
            fc_start = text_offset
            fc_raw = text_offset
        wd.extend(encoded)
        text_offset += len(encoded)
        para_fcs.append((fc_start, text_offset, prls))
        cps.append(cps[-1] + len(text))
        pcds.append(struct.pack("<HIH", 0, fc_raw, 0))

    struct.pack_into("<I", wd, cslw_pos + 2 + 3 * 4, cps[-1])

    # Align to 512-byte boundary and emit one or more 512-byte PapxFkp pages.
    while len(wd) % 512 != 0:
        wd.append(0)
    page_fcs: list[int] = [para_fcs[0][0]]
    page_pns: list[int] = []
    max_per_page = 12
    for start in range(0, len(para_fcs), max_per_page):
        chunk = para_fcs[start : start + max_per_page]
        fkp_pn = len(wd) // 512
        fkp = bytearray(512)
        cpara = len(chunk)
        fkp[511] = cpara
        first_fc = page_fcs[-1]
        rgfc = [first_fc] + [fc_end for _, fc_end, _ in chunk]
        for i, fc_val in enumerate(rgfc):
            struct.pack_into("<I", fkp, i * 4, fc_val)

        bx_base = 4 * (cpara + 1)
        cursor = 510  # grow PapxInFkp records backwards from end of page (2-byte aligned)
        for i, (_, _, prls) in enumerate(chunk):
            if not prls:
                fkp[bx_base + i * 13] = 0
                continue
            grpprl_in_papx = struct.pack("<H", 0) + prls  # istd=0 + Prls
            if len(grpprl_in_papx) % 2 == 1:
                rec = bytes([(len(grpprl_in_papx) + 1) // 2]) + grpprl_in_papx
            else:
                rec = bytes([0, len(grpprl_in_papx) // 2]) + grpprl_in_papx
            cursor -= len(rec)
            if cursor % 2 == 1:
                cursor -= 1
            assert cursor >= bx_base + cpara * 13
            fkp[cursor : cursor + len(rec)] = rec
            fkp[bx_base + i * 13] = cursor // 2
        wd.extend(fkp)
        page_fcs.append(rgfc[-1])
        page_pns.append(fkp_pn)

    # Build multi-page PlcfBtePapx and Clx inside 1Table.
    plcf_papx = struct.pack(f"<{len(page_fcs)}I", *page_fcs) + struct.pack(
        f"<{len(page_pns)}I", *page_pns
    )
    plc_pcd = struct.pack(f"<{len(cps)}I", *cps) + b"".join(pcds)
    clx = struct.pack("<BI", 0x02, len(plc_pcd)) + plc_pcd

    fc_papx = 16
    fc_clx = fc_papx + len(plcf_papx)
    tbl = b"\x00" * fc_papx + plcf_papx + clx
    struct.pack_into("<II", wd, cb_pos + 2 + 13 * 8, fc_papx, len(plcf_papx))
    struct.pack_into("<II", wd, cb_pos + 2 + 33 * 8, fc_clx, len(clx))

    streams: dict[str, bytes] = {"WordDocument": bytes(wd), "1Table": tbl}
    if data_stream is not None:
        streams["Data"] = data_stream
    return _build_ole2(streams)


def test_doc_papx_tables_preserve_empty_cells_multipara_nested_and_huge_papx() -> None:
    in_tbl = struct.pack("<HB", 0x2416, 1)  # sprmPFInTable=1
    ttp = struct.pack("<HBHB", 0x2416, 1, 0x2417, 1)  # sprmPFInTable=1, sprmPFTtp=1
    inner_cell = struct.pack("<HiHB", 0x6649, 2, 0x244B, 1)  # sprmPItap=2, sprmPFInnerTableCell=1
    inner_ttp = struct.pack("<HiHB", 0x6649, 2, 0x244C, 1)  # sprmPItap=2, sprmPFInnerTtp=1

    # Put one TTP's SPRMs inside Data stream via sprmPHugePapx (0x6646).
    huge_data = b"\x00" * 8 + struct.pack("<H", len(ttp)) + ttp
    huge_ref = struct.pack("<HI", 0x6646, 8)

    payload = _build_word97_doc_with_papx(
        [
            # Row 1: leading empty cell ("", "B", "C")
            ("\x07", True, in_tbl),
            ("B\x07", True, in_tbl),
            ("C\x07", True, in_tbl),
            ("\x07", True, ttp),
            # Row 2: consecutive middle empty cells ("A", "", "", "D")
            ("A\x07", True, in_tbl),
            ("\x07", True, in_tbl),
            ("\x07", True, in_tbl),
            ("D\x07", True, in_tbl),
            ("\x07", True, huge_ref),
            # Row 3: trailing empty cell ("甲", "乙", "")
            ("甲\x07", False, in_tbl),
            ("乙\x07", False, in_tbl),
            ("\x07", False, in_tbl),
            ("\x07", False, ttp),
            # Row 4: all-empty row (skipped, increments true row_number to 5 for next row)
            ("\x07", True, in_tbl),
            ("\x07", True, ttp),
            # Row 5: multi-paragraph cell + nested inner table (itap=2) inside col 2
            ("首段\r", False, in_tbl),
            ("次段\x07", False, in_tbl),
            ("内1\r", False, inner_cell),
            ("\r", False, inner_ttp),
            ("\x07", False, in_tbl),
            ("\x07", False, ttp),
            # Blank non-table paragraph separates Table 1 from Table 2
            ("\r", True, b""),
            # Table 2: single row ("T2A", "T2B")
            ("T2A\x07", True, in_tbl),
            ("T2B\x07", True, in_tbl),
            ("\x07", True, ttp),
        ],
        data_stream=huge_data,
    )
    doc = parse_bytes(payload, kind="doc", source_name="poi_style.doc")
    tables = [b for b in doc.blocks if b.locator.kind == LocatorKind.WORD_TABLE]
    assert len(tables) == 2
    t1 = tables[0]
    assert t1.rows is not None
    assert [r.cells for r in t1.rows] == [
        ("", "B", "C"),
        ("A", "", "", "D"),
        ("甲", "乙", ""),
        ("首段 次段", "内1"),
    ]
    assert [r.row_number for r in t1.rows] == [1, 2, 3, 5]
    assert tables[1].rows is not None
    assert tables[1].rows[0].cells == ("T2A", "T2B")

    # Fallback without PlcfBtePapx still preserves middle empty cell using header width.
    no_papx = _build_word97_doc(
        [("H1\x07H2\x07H3\x07\x07V1\x07\x07V3\x07\x07", True)]
    )
    fb_doc = parse_bytes(no_papx, kind="doc")
    assert fb_doc.blocks[0].rows is not None
    assert [r.cells for r in fb_doc.blocks[0].rows] == [("H1", "H2", "H3"), ("V1", "", "V3")]
    assert any("PlcfBtePapx" in d for d in fb_doc.diagnostics)


def test_html_preserves_div_section_span_and_bare_body_text_after_heading() -> None:
    html = (
        "<html><body>"
        "<!-- 注释不应出现 -->"
        "<h1>系统总览</h1>"
        "直接裸文本 <span>内联说明</span>"
        "<div>div 里的常见正文</div>"
        "<section><article>article 里的正文</article></section>"
        "<div>混合前文<p>中间段落</p>混合后文</div>"
        "</body></html>"
    ).encode()
    doc = parse_bytes(html, kind="html", source_name="divs.html")
    texts = [b.text for b in doc.blocks]
    assert texts == [
        "系统总览",
        "直接裸文本 内联说明",
        "div 里的常见正文",
        "article 里的正文",
        "混合前文",
        "中间段落",
        "混合后文",
    ]
    assert all(b.heading == "系统总览" for b in doc.blocks)
    assert all("注释不应出现" not in t for t in texts)


def test_html_inline_styling_preserves_technical_identifiers() -> None:
    html = (
        "<html><head><title>手册 <span>ERR-<b>404</b></span></title></head><body>"
        "<h1>故障 <code>ERR-<span>404</span></code> 排查</h1>"
        "<p>错误码 <code>ERR-<span>404</span></code> 见 "
        "<code>src/<mark>app</mark>.py</code>（版本 <b>v1.</b><i>2</i>.3）</p>"
        "<div>第一行<br>第二行 与 <span>alpha</span><!--note--><span>beta</span></div>"
        "裸文本 <span>foo<br>bar</span> <b>k8s-</b><em>v2</em>"
        "<table><tr><th>标识</th><th>说明</th></tr>"
        "<tr><td><code>ERR-<span>500</span></code></td>"
        "<td><p>第一段</p><p>第二段</p></td></tr></table>"
        "</body></html>"
    ).encode()
    doc = parse_bytes(html, kind="html", source_name="inline.html")
    block_texts = [b.text for b in doc.blocks if b.locator.kind == LocatorKind.HTML_BLOCK]
    assert block_texts == [
        "故障 ERR-404 排查",
        "错误码 ERR-404 见 src/app.py（版本 v1.2.3）",
        "第一行 第二行 与 alphabeta",
        "裸文本 foo bar k8s-v2",
    ]
    tbl = next(b for b in doc.blocks if b.locator.kind == LocatorKind.HTML_TABLE)
    assert tbl.rows is not None
    assert tbl.rows[1].cells == ("ERR-500", "第一段 第二段")


def test_adversarial_nested_doc_fields_empty_csv_meta_gb18030_and_pptx_group() -> None:
    # 1. Nested Word fields + empty document (ccpText == 0)
    nested = (
        "前文 \x13 IF \x13 PAGE \x14 1 \x15 = 1 \x14可见结果\x15 后文\r"
    )
    doc_nested = parse_bytes(_build_word97_doc([(nested, False)]), kind="doc")
    assert doc_nested.blocks[0].text == "前文 可见结果 后文"
    assert parse_bytes(_build_word97_doc([("", True)]), kind="doc").blocks == []

    # 2. Empty & header-only CSV
    assert parse_bytes(b"   \r\n", kind="csv").blocks == []
    hdr_only = parse_bytes(b"col1,col2\n", kind="csv", source_name="h.csv")
    assert len(chunk_document(hdr_only, table_mode="row")) == 1

    # 3. HTML with <meta charset="gb18030">
    gb_html = (
        "<html><head><meta http-equiv='Content-Type' content='text/html; charset=gb18030'></head>"
        "<body><p>中文编码自动识别</p></body></html>"
    ).encode("gb18030")
    hdoc = parse_bytes(gb_html, kind="html")
    assert hdoc.blocks[0].text == "中文编码自动识别"

    # 4. PPTX grouped shapes
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    grp = slide.shapes.add_group_shape()
    tb = grp.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(1))
    tb.text_frame.text = "组合图形内部文本"
    buf = io.BytesIO()
    prs.save(buf)
    pdoc = parse_bytes(buf.getvalue(), kind="pptx")
    assert any("组合图形内部文本" in b.text for b in pdoc.blocks)


def _append_zip_entry(archive: bytes, name: str, payload: bytes) -> bytes:
    """Return a copy of a ZIP-backed Office archive with one extra deflated member."""
    import zipfile

    src = zipfile.ZipFile(io.BytesIO(archive), "r")
    out = io.BytesIO()
    with src, zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            dst.writestr(info, src.read(info.filename))
        dst.writestr(name, payload)
    return out.getvalue()


def _minimal_office_archives() -> dict[str, bytes]:
    from docx import Document
    from openpyxl import Workbook
    from pptx import Presentation

    d = Document()
    d.add_paragraph("ok")
    dbuf = io.BytesIO()
    d.save(dbuf)

    wb = Workbook()
    wb.active.append(["k", "v"])
    xbuf = io.BytesIO()
    wb.save(xbuf)

    prs = Presentation()
    prs.slides.add_slide(prs.slide_layouts[6])
    pbuf = io.BytesIO()
    prs.save(pbuf)

    return {"docx": dbuf.getvalue(), "xlsx": xbuf.getvalue(), "pptx": pbuf.getvalue()}


def test_office_parsers_reject_ole2_dtd_bombs_and_zip_bombs() -> None:
    import zipfile

    from docloc import ParseOptions

    ole2 = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
    for kind in ("docx", "xlsx", "pptx"):
        with pytest.raises(ParseError) as enc:
            parse_bytes(ole2, kind=kind)
        assert enc.value.code == ErrorCode.ENCRYPTED_DOCUMENT

    archives = _minimal_office_archives()

    # Deflate ZIP bombs that stay under options.max_bytes but inflate past max_bytes * 8.
    bomb_payload = b"A" * (600 * 1024)
    for kind, raw in archives.items():
        bomb = _append_zip_entry(raw, "bomb.bin", bomb_payload)
        assert len(bomb) < 64 * 1024
        with pytest.raises(ParseError) as exc:
            parse_bytes(bomb, kind=kind, options=ParseOptions(max_bytes=64 * 1024))
        assert exc.value.code == ErrorCode.FILE_TOO_LARGE, kind

    # 4-layer DTD/ENTITY XML bomb inside XLSX must be rejected before openpyxl loads XML.
    entity_bomb = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<!DOCTYPE sst ['
        b'  <!ENTITY lol "lol">'
        b'  <!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
        b'  <!ENTITY lol2 "&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;">'
        b'  <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">'
        b']>'
        b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b"<si><t>&lol3;</t></si></sst>"
    )
    dtd_xlsx = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(archives["xlsx"]), "r") as src,
        zipfile.ZipFile(dtd_xlsx, "w", compression=zipfile.ZIP_DEFLATED) as dst,
    ):
        for info in src.infolist():
            if info.filename != "xl/sharedStrings.xml":
                dst.writestr(info, src.read(info.filename))
        dst.writestr("xl/sharedStrings.xml", entity_bomb)
    with pytest.raises(ParseError) as dtd_exc:
        parse_bytes(dtd_xlsx.getvalue(), kind="xlsx")
    assert dtd_exc.value.code == ErrorCode.CORRUPT_DOCUMENT


def test_docx_malformed_gridspan_raises_corrupt_document() -> None:
    import zipfile

    from docx import Document

    doc = Document()
    tbl = doc.add_table(rows=1, cols=2)
    tbl.cell(0, 0).text = "A"
    tbl.cell(0, 1).text = "B"
    buf = io.BytesIO()
    doc.save(buf)

    patched = io.BytesIO()
    injected = False
    with (
        zipfile.ZipFile(io.BytesIO(buf.getvalue()), "r") as src,
        zipfile.ZipFile(patched, "w", compression=zipfile.ZIP_DEFLATED) as dst,
    ):
        for info in src.infolist():
            raw = src.read(info.filename)
            if info.filename == "word/document.xml":
                replaced = raw.replace(
                    b"<w:tcPr>",
                    b'<w:tcPr><w:gridSpan w:val="notanint"/>',
                    1,
                )
                assert replaced != raw
                raw = replaced
                injected = True
            dst.writestr(info, raw)
    assert injected

    with pytest.raises(ParseError) as exc:
        parse_bytes(patched.getvalue(), kind="docx")
    assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT


def test_xlsx_bare_cr_normalizes_and_preserves_preview_row_numbers() -> None:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "SheetCR"
    ws.append(["键", "说明"])
    ws.append([None, None])
    ws.append(["ERR-1", "第一行\r第二行"])
    buf = io.BytesIO()
    wb.save(buf)

    doc = parse_bytes(buf.getvalue(), kind="xlsx", source_name="cr.xlsx")
    assert len(doc.blocks) == 1
    assert doc.blocks[0].rows is not None
    assert doc.blocks[0].rows[1].cells == ("ERR-1", "第一行 第二行")

    proj = build_reading_projection(doc)
    assert proj.block_row_numbers == ((0, (1, 3)),)
    chunks = chunk_document(doc, target_tokens=100, overlap_tokens=10, table_mode="row")
    ctx = extract_context_window(proj, chunks[0], before=0, after=0)
    assert ctx.status == "mapped"
    assert ctx.cited_ranges == ((1, 2),)


def test_empty_tables_do_not_advance_index_or_invent_heading() -> None:
    from docx import Document
    from pptx import Presentation
    from pptx.util import Inches

    word = Document()
    word.add_table(rows=2, cols=2)  # completely empty table
    real_tbl = word.add_table(rows=2, cols=2)
    real_tbl.cell(0, 0).text, real_tbl.cell(0, 1).text = "k", "v"
    real_tbl.cell(1, 0).text, real_tbl.cell(1, 1).text = "a", "1"
    wbuf = io.BytesIO()
    word.save(wbuf)

    wdoc = parse_bytes(wbuf.getvalue(), kind="docx", source_name="empty_tbl.docx")
    wtables = [b for b in wdoc.blocks if b.locator.kind == LocatorKind.WORD_TABLE]
    assert len(wtables) == 1
    assert wtables[0].locator.table == 0
    assert wtables[0].locator.format_label() == "Table 1"
    assert wtables[0].heading is None
    assert wtables[0].locator.heading is None

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    slide.shapes.add_table(2, 2, Inches(1), Inches(1), Inches(3), Inches(1))  # empty
    ptbl = slide.shapes.add_table(2, 2, Inches(1), Inches(3), Inches(3), Inches(1)).table
    ptbl.cell(0, 0).text, ptbl.cell(0, 1).text = "col1", "col2"
    ptbl.cell(1, 0).text, ptbl.cell(1, 1).text = "x", "y"
    pbuf = io.BytesIO()
    prs.save(pbuf)

    pdoc = parse_bytes(pbuf.getvalue(), kind="pptx", source_name="empty_tbl.pptx")
    ptables = [b for b in pdoc.blocks if b.locator.kind == LocatorKind.SLIDE_TABLE]
    assert len(ptables) == 1
    assert ptables[0].locator.table == 0
    assert ptables[0].locator.format_label() == "Slide 1 Table 1"


def test_csv_strict_quotes_tsv_unescaped_quotes_and_oversized_field_diagnostic() -> None:
    import csv

    # TSV with unescaped '"' must not swallow subsequent rows.
    tsv_raw = b'key\tval\n"unclosed\t1\nnext\t2\n'
    tsv_doc = parse_bytes(tsv_raw, kind="tsv", source_name="quotes.tsv")
    assert tsv_doc.blocks[0].rows is not None
    assert [r.cells for r in tsv_doc.blocks[0].rows] == [
        ("key", "val"),
        ('"unclosed', "1"),
        ("next", "2"),
    ]

    # CSV strict=True rejects malformed quotes honestly.
    for bad_csv in (b'a,b\n"x"y,1\n', b'a,b\n"unclosed\n'):
        with pytest.raises(ParseError) as exc:
            parse_bytes(bad_csv, kind="csv", source_name="bad.csv")
        assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    # Oversized CSV field reports FILE_TOO_LARGE naming the field size limit.
    limit = csv.field_size_limit()
    huge_csv = b"k,v\na," + b"x" * (limit + 10) + b"\n"
    with pytest.raises(ParseError) as huge_exc:
        parse_bytes(huge_csv, kind="csv", source_name="huge_field.csv")
    assert huge_exc.value.code == ErrorCode.FILE_TOO_LARGE
    assert "field size limit" in huge_exc.value.message
