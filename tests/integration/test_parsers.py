"""Parsers: real multi-format extraction, locators and honest failure codes."""

from __future__ import annotations

import io
import subprocess

import pytest
from pypdf import PdfWriter
from tests.course_format_fixtures import add_text_page

from kb_management.parsers import (
    OCRAdapter,
    ParseFailure,
    ParseOptions,
    ParserRegistry,
)


def _registry() -> ParserRegistry:
    return ParserRegistry()


async def test_markdown_and_text_keep_true_line_numbers() -> None:
    registry = _registry()
    markdown = "# 安装\n\n第一段\n\n## 配置\n\n第二段\n".encode()
    parsed = await registry.parse("md", io.BytesIO(markdown))
    assert [block.text for block in parsed.blocks] == [
        "# 安装", "第一段", "## 配置", "第二段"
    ]
    assert parsed.blocks[0].locator.kind == "markdown_lines"
    assert (parsed.blocks[0].locator.start_line, parsed.blocks[0].locator.end_line) == (1, 1)
    assert parsed.blocks[1].locator.start_line == 3
    assert parsed.blocks[0].heading == "安装"
    assert parsed.blocks[2].heading == "配置"

    text = await registry.parse("txt", io.BytesIO("第一行\n第二行\n".encode()))
    assert text.blocks[0].locator.kind == "text_lines"
    assert text.blocks[0].text == "第一行\n第二行"

    legacy = await registry.parse("txt", io.BytesIO("中文内容\n".encode("gb18030")))
    assert legacy.blocks[0].text == "中文内容"
    assert any("gb18030" in line for line in legacy.diagnostics)


async def test_docx_paragraphs_and_tables_are_located() -> None:
    from docx import Document

    document = Document()
    document.add_heading("安装指南", level=1)
    document.add_paragraph("第一步：下载")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "名称"
    table.cell(0, 1).text = "值"
    table.cell(1, 0).text = "端口"
    table.cell(1, 1).text = "8000"
    buffer = io.BytesIO()
    document.save(buffer)

    parsed = await _registry().parse("docx", io.BytesIO(buffer.getvalue()))
    kinds = [block.locator.kind for block in parsed.blocks]
    assert kinds == ["word_paragraph", "word_paragraph", "word_table"]
    assert parsed.blocks[0].heading == "安装指南"
    assert "端口\t8000" in parsed.blocks[2].text


async def test_xlsx_keeps_sheet_and_cell_range() -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "参数"
    sheet.append(["键", "值"])
    sheet.append(["host", "127.0.0.1"])
    buffer = io.BytesIO()
    workbook.save(buffer)

    parsed = await _registry().parse("xlsx", io.BytesIO(buffer.getvalue()))
    assert parsed.blocks[0].locator.sheet == "参数"
    assert parsed.blocks[0].locator.cell_range == "A1:B2"
    assert "host\t127.0.0.1" in parsed.blocks[0].text


async def test_reparsed_documents_delegate_to_docloc_with_verified_provenance() -> None:
    from docx import Document
    from openpyxl import Workbook

    from kb_management.chunking import Chunker
    from qa_contracts.knowledge import ChunkProfile

    word = Document()
    word.add_heading("Section One", level=1)
    word.add_paragraph("Word body")
    word.add_table(rows=1, cols=2).cell(0, 0).text = "Label"
    word_buffer = io.BytesIO()
    word.save(word_buffer)

    workbook = Workbook()
    workbook.active["A1"] = "Header"
    workbook.active["A3"] = "line one\nline two"
    xlsx_buffer = io.BytesIO()
    workbook.save(xlsx_buffer)

    pdf = PdfWriter()
    pdf.add_blank_page(width=100, height=100)
    add_text_page(pdf, "native page two")
    pdf_buffer = io.BytesIO()
    pdf.write(pdf_buffer)

    # Plan Option B: all core formats delegate cleanly to docloc 0.3.0
    # (fenced code block protection, intact Unicode words, DOCX heading inheritance,
    # and canonical non-empty XLSX cell_range coordinates).
    cases = (
        (
            "md", b"# Guide\n\n~~~python\n# comment\n\nx = 1\n~~~\n",
            [("# Guide", "Guide"), ("~~~python\n# comment\n\nx = 1\n~~~", "Guide")],
        ),
        (
            "txt", "  café  \n".encode(),
            [("café", None)],
        ),
        (
            "docx", word_buffer.getvalue(),
            [
                ("Section One", "Section One"),
                ("Word body", "Section One"),
                ("Label", "Section One"),
            ],
        ),
        (
            "xlsx", xlsx_buffer.getvalue(),
            [("Header\nline one line two", "Sheet")],
        ),
        (
            "pdf", pdf_buffer.getvalue(),
            [("native page two", None)],
        ),
    )
    registry = _registry()
    chunker = Chunker()
    profile = ChunkProfile(target_tokens=50, overlap_tokens=0)
    for kind, data, expected_chunks in cases:
        parsed = await registry.parse(kind, io.BytesIO(data))
        chunks = chunker.split(
            parsed, kb_id="kb", version_id="v", revision_id="rev", profile=profile
        )
        assert [(chunk.text, chunk.locator.heading) for chunk in chunks] == expected_chunks, kind
        assert [chunker.map_locator(chunk, parsed.blocks) for chunk in chunks] == [
            chunk.locator for chunk in chunks
        ], kind
        if kind == "xlsx":
            assert chunks[0].locator.cell_range == "A1:A1,A3:A3"


async def test_pdf_requires_explicit_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)

    with pytest.raises(ParseFailure) as excinfo:
        await _registry().parse("pdf", io.BytesIO(buffer.getvalue()))
    assert excinfo.value.code == "OCR_REQUIRED"

    with pytest.raises(ParseFailure) as excinfo:
        await _registry().parse(
            "pdf", io.BytesIO(buffer.getvalue()), ParseOptions(ocr_enabled=True)
        )
    assert excinfo.value.code == "OCR_UNAVAILABLE"


async def test_ocr_only_renders_missing_pages_and_preserves_page_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    add_text_page(writer, "native text")
    buffer = io.BytesIO()
    writer.write(buffer)
    calls: list[list[str]] = []

    def run(args, **kwargs):
        calls.append(args)
        if args[1] == "--list-langs":
            return subprocess.CompletedProcess(args, 0, stdout=b"Languages:\neng\nchi_sim\n")
        assert kwargs["input"].startswith(b"P5\n")
        return subprocess.CompletedProcess(args, 0, stdout="识别文字\n".encode())

    monkeypatch.setattr("shutil.which", lambda name: name)
    monkeypatch.setattr("subprocess.run", run)
    registry = ParserRegistry(
        default_options=ParseOptions(ocr_enabled=True, ocr_language="chi_sim+eng")
    )
    parsed = await registry.parse("pdf", io.BytesIO(buffer.getvalue()))
    assert [(block.locator.page, block.text) for block in parsed.blocks] == [
        (1, "识别文字"), (2, "native text"),
    ]
    assert not parsed.needs_ocr
    assert calls == [
        ["tesseract", "--list-langs"],
        ["tesseract", "stdin", "stdout", "-l", "chi_sim+eng"],
    ]


async def test_corrupt_files_report_specific_codes() -> None:
    registry = _registry()
    for kind in ("docx", "xlsx", "pdf"):
        with pytest.raises(ParseFailure) as excinfo:
            await registry.parse(kind, io.BytesIO(b"not a real document"))
        assert excinfo.value.code in {"CORRUPT_DOCUMENT", "ENCRYPTED_DOCUMENT"}

    with pytest.raises(ParseFailure) as excinfo:
        await registry.parse("exe", io.BytesIO(b"MZ"))
    assert excinfo.value.code == "UNSUPPORTED_FORMAT"


async def test_size_limit_is_enforced() -> None:
    with pytest.raises(ParseFailure) as excinfo:
        await _registry().parse(
            "txt", io.BytesIO(b"x" * 200), ParseOptions(max_bytes=100)
        )
    assert excinfo.value.code == "FILE_TOO_LARGE"


def test_capabilities_report_missing_tools_without_claiming_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    capabilities = {item.kind: item for item in _registry().capabilities()}
    assert capabilities["md"].available
    assert capabilities["docx"].available
    assert capabilities["doc"].diagnostic or capabilities["doc"].available
    assert capabilities["ocr"].available is False


def test_ocr_adapter_refuses_instead_of_returning_empty_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(ParseFailure) as excinfo:
        _run(OCRAdapter().extract(io.BytesIO(b"x"), ParseOptions()))
    assert excinfo.value.code == "OCR_UNAVAILABLE"


async def test_legacy_doc_parses_without_libreoffice_and_rejects_corrupt_ole2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    # Pure-Python DocParser handles RTF/HTML/DOCX/OLE2 .doc without LibreOffice.
    rtf_doc = await ParserRegistry().parse(
        "doc", io.BytesIO(rb"{\rtf1\ansi Legacy doc paragraph.\par}")
    )
    assert [block.text for block in rtf_doc.blocks] == ["Legacy doc paragraph."]

    with pytest.raises(ParseFailure) as excinfo:
        await ParserRegistry().parse("doc", io.BytesIO(b"\xd0\xcf\x11\xe0"))
    assert excinfo.value.code == "CORRUPT_DOCUMENT"


async def test_extended_docloc_formats_parse_chunk_and_verify_end_to_end() -> None:
    import zipfile

    from kb_management.chunking import Chunker
    from qa_contracts.knowledge import ChunkProfile

    registry = _registry()
    chunker = Chunker()
    profile = ChunkProfile(target_tokens=80, overlap_tokens=10)

    # 1. TSV with real 1-based TableRow & per-row cell_range
    tsv = await registry.parse(
        "tsv", io.BytesIO("键\t值\nhost\t127.0.0.1\nport\t8000\n".encode()), source_name="cfg.tsv"
    )
    tsv_chunks = chunker.split(tsv, kb_id="kb", version_id="v", revision_id="r", profile=profile)
    assert len(tsv_chunks) == 2
    assert tsv_chunks[0].locator.sheet == "cfg"
    assert tsv_chunks[1].locator.cell_range == "A1:B1,A3:B3"
    assert tsv_chunks[1].text == "键\t值\nport\t8000"
    for chunk in tsv_chunks:
        chunker.map_locator(chunk, tsv.blocks)

    # 2. Local HTML with table & inline identifier continuity (no trafilatura rejection)
    html = await registry.parse(
        "html",
        io.BytesIO(
            b"<html><body><h1>API</h1><p>Code <code>ERR</code>-<span>404</span></p>"
            b"<table><tr><th>K</th><th>V</th></tr><tr><td>a</td><td>1</td></tr></table>"
            b"</body></html>"
        ),
    )
    html_chunks = chunker.split(html, kb_id="kb", version_id="v", revision_id="r", profile=profile)
    assert any("ERR-404" in c.text and c.locator.kind == "html_block" for c in html_chunks)
    assert any(c.locator.kind == "html_table" and c.locator.table == 0 for c in html_chunks)
    for chunk in html_chunks:
        chunker.map_locator(chunk, html.blocks)

    # 3. EPUB e-book with chapter & table locators
    epub_buf = io.BytesIO()
    with zipfile.ZipFile(epub_buf, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "c.opf",
            '<package><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>Book</dc:title></metadata><manifest>"
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr(
            "c1.xhtml",
            "<html><body><p>章节正文。</p>"
            "<table><tr><th>项</th><th>值</th></tr><tr><td>A</td><td>1</td></tr></table>"
            "</body></html>",
        )
    epub = await registry.parse("epub", io.BytesIO(epub_buf.getvalue()))
    epub_chunks = chunker.split(epub, kb_id="kb", version_id="v", revision_id="r", profile=profile)
    assert any(c.locator.kind == "epub_section" and c.locator.page == 1 for c in epub_chunks)
    assert any(c.locator.kind == "epub_table" and c.locator.table == 0 for c in epub_chunks)
    for chunk in epub_chunks:
        chunker.map_locator(chunk, epub.blocks)

    # 4. RTF & RST & MHT
    rtf = await registry.parse("rtf", io.BytesIO(rb"{\rtf1\ansi Help note.\par}"))
    assert [b.text for b in rtf.blocks] == ["Help note."]

    rst = await registry.parse("rst", io.BytesIO("标题\n====\n\n正文。\n".encode()))
    assert any(b.heading == "标题" and "正文" in b.text for b in rst.blocks)

    mht = await registry.parse(
        "mht",
        io.BytesIO(
            b"MIME-Version: 1.0\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
            b"<html><body><p>MHT Help</p></body></html>"
        ),
    )
    assert [b.text for b in mht.blocks] == ["MHT Help"]


def _run(awaitable):
    import asyncio

    return asyncio.run(awaitable)


async def test_table_of_contents_leaders_are_not_indexable_chunks() -> None:
    """PDF TOC dot leaders ("... 49") embed as NaN on some runtimes.

    They carry no retrievable text; skipping them keeps a snapshot build from
    failing on a whole document because one page is a table of contents.
    """
    from kb_management.chunking import Chunker
    from qa_contracts.knowledge import (
        ChunkProfile,
        Locator,
        LocatorKind,
        ParsedBlock,
        ParsedDocument,
    )

    toc = "第一章 .............. 12\n第二章 ................... 49\n......"
    body = "技能检定：掷百分骰，结果小于等于技能值即成功。"
    document = ParsedDocument(
        blocks=[
            ParsedBlock(text=toc, locator=Locator(kind=LocatorKind.PDF_PAGE, page=1)),
            ParsedBlock(text=body, locator=Locator(kind=LocatorKind.PDF_PAGE, page=2)),
        ]
    )
    chunks = Chunker().split(
        document,
        kb_id="kb",
        version_id="v",
        revision_id="r",
        profile=ChunkProfile(target_tokens=120, overlap_tokens=20),
    )
    assert [chunk.text for chunk in chunks] == [body]
    assert chunks[0].locator.page == 2


def _build_ole2_for_test(streams: dict[str, bytes]) -> bytes:
    import math
    import struct

    end_of_chain = 0xFFFFFFFE
    free_sect = 0xFFFFFFFF
    fat_sect = 0xFFFFFFFD
    no_stream = 0xFFFFFFFF
    sector_size = 512
    padded: list[tuple[str, bytes, int]] = []
    for name, payload in streams.items():
        orig_len = len(payload)
        stored = payload if len(payload) >= 4096 else payload + b"\x00" * (4096 - len(payload))
        rem = len(stored) % sector_size
        if rem:
            stored += b"\x00" * (sector_size - rem)
        padded.append((name, stored, orig_len))

    data_sectors: list[bytes] = []
    stream_meta: list[tuple[str, int, int]] = []
    fat_entries: list[int] = [end_of_chain]
    for name, stored, orig_len in padded:
        start_sec = len(fat_entries)
        n_sec = len(stored) // sector_size
        for i in range(n_sec):
            data_sectors.append(stored[i * sector_size : (i + 1) * sector_size])
            fat_entries.append(start_sec + i + 1 if i + 1 < n_sec else end_of_chain)
        stream_meta.append((name, start_sec, orig_len))

    fat_sec_count = 1
    while math.ceil((len(fat_entries) + fat_sec_count) / 128) > fat_sec_count:
        fat_sec_count += 1
    fat_start = len(fat_entries)
    fat_entries.extend([fat_sect] * fat_sec_count)
    fat_entries.extend([free_sect] * (fat_sec_count * 128 - len(fat_entries)))
    fat_bytes = struct.pack(f"<{len(fat_entries)}I", *fat_entries)

    def dir_entry(
        name: str, obj_type: int, start_sec: int, size: int,
        *, right: int = no_stream, child: int = no_stream,
    ) -> bytes:
        utf16 = (name + "\x00").encode("utf-16-le")
        return struct.pack(
            "<64sHBBIII16sIQQIIQ",
            utf16.ljust(64, b"\x00"), len(utf16), obj_type, 1, no_stream, right, child,
            b"\x00" * 16, 0, 0, 0, start_sec, size, 0,
        )[:128]

    entries = [dir_entry("Root Entry", 5, end_of_chain, 0, child=1 if stream_meta else no_stream)]
    for idx, (name, start_sec, orig_len) in enumerate(stream_meta, start=1):
        right = idx + 1 if idx < len(stream_meta) else no_stream
        entries.append(dir_entry(name, 2, start_sec, max(orig_len, 4096), right=right))
    while len(entries) < 4:
        entries.append(b"\x00" * 128)
    difat = [fat_start + i for i in range(fat_sec_count)] + [free_sect] * (109 - fat_sec_count)
    header = struct.pack(
        "<8s16sHHHHHHIIIIIIIIII",
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"\x00" * 16, 0x003E, 0x0003, 0xFFFE, 9, 6,
        0, 0, 0, fat_sec_count, 0, 0, 0x1000, end_of_chain, 0, end_of_chain, 0,
    ) + struct.pack("<109I", *difat)
    return header + b"".join(entries) + b"".join(data_sectors) + fat_bytes


def _encode_encint(value: int) -> bytes:
    if value == 0:
        return b"\x00"
    parts: list[int] = []
    while value > 0:
        parts.append(value & 0x7F)
        value >>= 7
    parts.reverse()
    return bytes(
        part | (0x80 if i < len(parts) - 1 else 0) for i, part in enumerate(parts)
    )


def _build_chm_for_test(sec0_files: dict[str, bytes]) -> bytes:
    import struct

    sec0_buf = bytearray()
    entries: list[tuple[str, int, int, int]] = []
    for name, content in sec0_files.items():
        entries.append((name, 0, len(sec0_buf), len(content)))
        sec0_buf.extend(content)
    chunk_size = 4096
    pmgl_body = bytearray()
    for name, section, offset, length in sorted(entries, key=lambda item: item[0].lower()):
        name_bytes = name.encode("utf-8")
        pmgl_body.extend(_encode_encint(len(name_bytes)))
        pmgl_body.extend(name_bytes)
        pmgl_body.extend(_encode_encint(section))
        pmgl_body.extend(_encode_encint(offset))
        pmgl_body.extend(_encode_encint(length))
    free_space = chunk_size - 20 - len(pmgl_body)
    pmgl_chunk = (
        struct.pack("<4sIIii", b"PMGL", free_space, 0, -1, -1)
        + bytes(pmgl_body)
        + b"\x00" * free_space
    )
    itsp_header = (
        struct.pack("<4sIIIIIIiiiiII", b"ITSP", 1, 84, 10, chunk_size, 2, 1, -1, 0, 0, -1, 1, 0x409)
        + b"\x00" * (84 - 52)
    )
    dir_bytes = itsp_header + pmgl_chunk
    itsf_len, sec0_table_len = 96, 24
    dir_off = itsf_len + sec0_table_len
    content_off = dir_off + len(dir_bytes)
    itsf_header = (
        struct.pack("<4sIIIII", b"ITSF", 3, itsf_len, 1, 0, 0x0409)
        + b"\x00" * 32
        + struct.pack("<QQQQQ", itsf_len, sec0_table_len, dir_off, len(dir_bytes), content_off)
    )
    return itsf_header + b"\x00" * sec0_table_len + dir_bytes + bytes(sec0_buf)


def _build_biff8_xls_for_test(sheet_name: str, rows: list[tuple[int, list[str | float]]]) -> bytes:
    import struct

    def rec(rec_id: int, payload: bytes) -> bytes:
        return struct.pack("<HH", rec_id, len(payload)) + payload

    globals_bof = rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0005, 0, 0, 0, 0x0600))
    codepage = rec(0x0042, struct.pack("<H", 0x04B0))
    datemode = rec(0x0022, struct.pack("<H", 0))
    name_bytes = sheet_name.encode("utf-16-le")
    eof = rec(0x000A, b"")
    bs_len = 4 + len(struct.pack("<IBBBB", 0, 0, 0, len(sheet_name), 1) + name_bytes)
    sheet_offset = len(globals_bof) + len(codepage) + len(datemode) + bs_len + len(eof)
    boundsheet = rec(
        0x0085, struct.pack("<IBBBB", sheet_offset, 0, 0, len(sheet_name), 1) + name_bytes
    )
    sheet_recs = [rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0010, 0, 0, 0, 0x0600))]
    for row_idx, cells in rows:
        for col_idx, val in enumerate(cells):
            if isinstance(val, int | float):
                payload = struct.pack("<HHHd", row_idx, col_idx, 0, float(val))
                sheet_recs.append(rec(0x0203, payload))
            elif val:
                u16 = val.encode("utf-16-le")
                sheet_recs.append(
                    rec(0x0204, struct.pack("<HHHHB", row_idx, col_idx, 0, len(val), 1) + u16)
                )
    sheet_recs.append(eof)
    return _build_ole2_for_test(
        {"Workbook": globals_bof + codepage + datemode + boundsheet + eof + b"".join(sheet_recs)}
    )


async def test_chm_xls_htm_mhtml_and_word6_conversion_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import struct

    registry = _registry()

    # 1. CHM
    chm_bytes = _build_chm_for_test({
        "/topic1.htm": (
            b"<html><head><title>Help Topic</title></head>"
            b"<body><h1>Install</h1><p>Run setup.</p></body></html>"
        ),
    })
    chm = await registry.parse("chm", io.BytesIO(chm_bytes), source_name="manual.chm")
    assert any(b.locator.kind == "help_topic" and "Run setup." in b.text for b in chm.blocks)

    # 2. XLS
    xls_bytes = _build_biff8_xls_for_test("Params", [(0, ["Key", "Value"]), (1, ["port", 8000])])
    xls = await registry.parse("xls", io.BytesIO(xls_bytes), source_name="cfg.xls")
    assert xls.blocks[0].locator.kind == "excel_range"
    assert xls.blocks[0].locator.sheet == "Params"
    assert "port\t8000" in xls.blocks[0].text

    # 3. HTM
    htm = await registry.parse(
        "htm", io.BytesIO(b"<html><body><h2>Guide</h2><p>Hello HTM</p></body></html>")
    )
    assert any(b.locator.kind == "html_block" and b.text == "Hello HTM" for b in htm.blocks)

    # 4. MHTML
    mhtml_bytes = (
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/related; boundary="B1"\r\n\r\n'
        b"--B1\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        b"<html><body><h1>MHTML</h1><p>Saved page body</p></body></html>\r\n"
        b"--B1--\r\n"
    )
    mhtml = await registry.parse("mhtml", io.BytesIO(mhtml_bytes), source_name="saved.mhtml")
    assert any("Saved page body" in b.text for b in mhtml.blocks)

    # 5. Word 6.0/95 binary .doc without LibreOffice -> CONVERSION_UNAVAILABLE
    monkeypatch.setattr("shutil.which", lambda name: None)
    word6_stream = bytearray(0x100)
    struct.pack_into("<H", word6_stream, 0x0000, 0xA5DC)
    word6_doc = _build_ole2_for_test({"WordDocument": bytes(word6_stream)})
    with pytest.raises(ParseFailure) as excinfo:
        await ParserRegistry().parse("doc", io.BytesIO(word6_doc))
    assert excinfo.value.code == "CONVERSION_UNAVAILABLE"
    assert "Word 6.0/95" in excinfo.value.message
