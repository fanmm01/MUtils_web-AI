"""Multi-format parser tests: real extraction, true locators, and honest failure codes."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from docloc import (
    ErrorCode,
    Locator,
    LocatorKind,
    ParsedBlock,
    ParsedDocument,
    ParseError,
    ParseOptions,
    ParserCapability,
    ParserRegistry,
    parse_bytes,
    parse_file,
)


def _add_pdf_text_page(writer: PdfWriter, text: str) -> None:
    page = writer.add_blank_page(width=500, height=180)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 24 Tf 20 80 Td ({text}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)


def test_markdown_true_lines_headings_and_fenced_code_blocks() -> None:
    md = (
        "# 安装指南\r\n"
        "\r\n"
        "第一段说明。\r\n"
        "\r\n"
        "```python\r\n"
        "# 这是代码块里的注释，不是标题\r\n"
        "\r\n"
        "print('ERR-404')\r\n"
        "```\r\n"
        "\r\n"
        "## 配置项 ##\r\n"
        "\r\n"
        "第二段说明。\r\n"
    )
    doc = parse_bytes(md.encode("utf-8"), kind="md", source_name="guide.md")

    assert doc.format == "md"
    assert doc.reading_format == "markdown"
    assert "\r" not in doc.reading_text
    assert [block.text for block in doc.blocks] == [
        "# 安装指南",
        "第一段说明。",
        "```python\n# 这是代码块里的注释，不是标题\n\nprint('ERR-404')\n```",
        "## 配置项 ##",
        "第二段说明。",
    ]
    assert (doc.blocks[0].locator.start_line, doc.blocks[0].locator.end_line) == (1, 1)
    assert doc.blocks[0].heading == "安装指南"
    assert doc.blocks[1].heading == "安装指南"
    assert (doc.blocks[2].locator.start_line, doc.blocks[2].locator.end_line) == (5, 9)
    assert doc.blocks[2].heading == "安装指南"
    assert doc.blocks[3].heading == "配置项"
    assert (doc.blocks[4].locator.start_line, doc.blocks[4].locator.end_line) == (13, 13)
    assert doc.blocks[4].heading == "配置项"


def test_text_encodings_bom_and_gb18030() -> None:
    utf16 = parse_bytes("第一行\n第二行\n".encode("utf-16"), kind="txt")
    assert utf16.blocks[0].text == "第一行\n第二行"
    assert (utf16.blocks[0].locator.start_line, utf16.blocks[0].locator.end_line) == (1, 2)
    assert any("utf-16" in item for item in utf16.diagnostics)

    utf32 = parse_bytes("内容 UTF32\n".encode("utf-32"), kind="txt")
    assert utf32.blocks[0].text == "内容 UTF32"
    assert any("utf-32" in item for item in utf32.diagnostics)

    gb = parse_bytes("中文内容\n".encode("gb18030"), kind="txt")
    assert gb.blocks[0].text == "中文内容"
    assert any("gb18030" in item for item in gb.diagnostics)

    with pytest.raises(ParseError) as exc_info:
        parse_bytes(b"\xff\xfe\x00", kind="txt")
    assert exc_info.value.code == ErrorCode.UNSUPPORTED_ENCODING


def test_docx_paragraphs_heading_inheritance_and_tables() -> None:
    document = Document()
    document.add_heading("系统配置", level=1)
    document.add_paragraph("请核对以下端口参数。")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "参数"
    table.cell(0, 1).text = "默认值"
    table.cell(1, 0).text = "端口"
    table.cell(1, 1).text = "8080"
    buf = io.BytesIO()
    document.save(buf)

    parsed = parse_bytes(buf.getvalue(), kind="docx", source_name="cfg.docx")
    assert [block.locator.kind for block in parsed.blocks] == [
        LocatorKind.WORD_PARAGRAPH,
        LocatorKind.WORD_PARAGRAPH,
        LocatorKind.WORD_TABLE,
    ]
    assert parsed.blocks[0].locator.paragraph == 0
    assert parsed.blocks[1].locator.paragraph == 1
    assert parsed.blocks[1].heading == "系统配置"
    assert parsed.blocks[2].locator.table == 0
    assert parsed.blocks[2].locator.paragraph is None
    assert parsed.blocks[2].heading == "系统配置"
    assert parsed.blocks[2].rows is not None
    assert len(parsed.blocks[2].rows) == 2
    assert parsed.blocks[2].rows[1].cells == ("端口", "8080")


def test_xlsx_sheets_skip_blank_rows_and_preserve_real_row_numbers() -> None:
    wb = Workbook()
    sheet = wb.active
    sheet.title = "参数表"
    sheet.append([None, None])  # row 1 blank
    sheet.append(["键", "值"])  # row 2 header
    sheet.append([None, None])  # row 3 blank
    sheet.append(["host", "127.0.0.1"])  # row 4 data
    sheet.append(["port", "8000"])  # row 5 data
    second = wb.create_sheet("空表")
    second.append([None, None])
    buf = io.BytesIO()
    wb.save(buf)

    parsed = parse_bytes(buf.getvalue(), kind="xlsx", source_name="params.xlsx")
    assert len(parsed.blocks) == 1
    block = parsed.blocks[0]
    assert block.locator.kind == LocatorKind.EXCEL_RANGE
    assert block.locator.sheet == "参数表"
    assert block.locator.cell_range == "A2:B2,A4:B5"
    assert block.rows is not None
    assert [row.row_number for row in block.rows] == [2, 4, 5]


def test_pdf_native_encrypted_ocr_required_and_ocr_hook() -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=400, height=180)
    _add_pdf_text_page(writer, "native page two")
    buf = io.BytesIO()
    writer.write(buf)

    # Mixed PDF: page 1 empty, page 2 native text.
    mixed = parse_bytes(buf.getvalue(), kind="pdf", source_name="mixed.pdf")
    assert len(mixed.blocks) == 1
    assert mixed.blocks[0].locator.page == 2
    assert "native page two" in mixed.blocks[0].text
    assert mixed.needs_ocr is True
    assert mixed.empty_pages == [1]

    # Custom OCRHook receives only missing page [1] and merges in page order.
    seen_pages: list[int] = []

    class DummyOCR:
        def extract_pages(
            self, data: bytes, page_numbers: list[int], options: ParseOptions
        ) -> list[ParsedBlock]:
            seen_pages.extend(page_numbers)
            return [
                ParsedBlock(
                    text="OCR recognized page one",
                    locator=Locator(kind=LocatorKind.PDF_PAGE, page=p),
                )
                for p in page_numbers
            ]

    resolved = parse_bytes(buf.getvalue(), kind="pdf", ocr_hook=DummyOCR())
    assert seen_pages == [1]
    assert [(b.locator.page, b.text) for b in resolved.blocks] == [
        (1, "OCR recognized page one"),
        (2, "native page two"),
    ]
    assert resolved.needs_ocr is False
    assert resolved.empty_pages == []

    # Pure blank/scan PDF fails closed by default, or returns needs_ocr when allowed.
    blank_writer = PdfWriter()
    blank_writer.add_blank_page(width=200, height=200)
    blank_buf = io.BytesIO()
    blank_writer.write(blank_buf)

    with pytest.raises(ParseError) as exc_info:
        parse_bytes(blank_buf.getvalue(), kind="pdf")
    assert exc_info.value.code == ErrorCode.OCR_REQUIRED

    allowed = parse_bytes(
        blank_buf.getvalue(),
        kind="pdf",
        options=ParseOptions(fail_on_ocr_required=False),
    )
    assert allowed.blocks == []
    assert allowed.needs_ocr is True
    assert allowed.empty_pages == [1]

    # Encrypted PDF fails without password and succeeds with right password.
    enc_writer = PdfWriter()
    _add_pdf_text_page(enc_writer, "secret pdf text")
    enc_writer.encrypt("s3cret")
    enc_buf = io.BytesIO()
    enc_writer.write(enc_buf)

    with pytest.raises(ParseError) as enc_err:
        parse_bytes(enc_buf.getvalue(), kind="pdf")
    assert enc_err.value.code == ErrorCode.ENCRYPTED_DOCUMENT

    unlocked = parse_bytes(
        enc_buf.getvalue(),
        kind="pdf",
        options=ParseOptions(pdf_password="s3cret"),
    )
    assert "secret pdf text" in unlocked.blocks[0].text


@pytest.mark.parametrize(
    "locators",
    [
        [Locator(kind=LocatorKind.PDF_PAGE, page=99)],
        [Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=1)],
        [Locator(kind=LocatorKind.PDF_PAGE)],
        [Locator(kind=LocatorKind.PDF_PAGE, page=1)] * 2,
    ],
)
def test_ocr_hook_rejects_invalid_or_duplicate_page_locators(locators: list[Locator]) -> None:
    class InvalidOCR:
        def extract_pages(
            self, data: bytes, page_numbers: list[int], options: ParseOptions
        ) -> list[ParsedBlock]:
            assert page_numbers == [1]
            return [ParsedBlock("OCR text", locator) for locator in locators]

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    scanned = io.BytesIO()
    writer.write(scanned)
    with pytest.raises(ParseError) as exc_info:
        parse_bytes(scanned.getvalue(), kind="pdf", ocr_hook=InvalidOCR())
    assert exc_info.value.code == ErrorCode.OCR_FAILED

    _add_pdf_text_page(writer, "native page two")
    mixed = io.BytesIO()
    writer.write(mixed)
    result = parse_bytes(mixed.getvalue(), kind="pdf", ocr_hook=InvalidOCR())
    assert [(block.locator.page, block.text) for block in result.blocks] == [(2, "native page two")]
    assert result.needs_ocr
    assert result.empty_pages == [1]
    assert any(message.startswith("OCR_FAILED:") for message in result.diagnostics)


def test_corrupt_oversized_unsupported_and_custom_parser(tmp_path: Path) -> None:
    for kind in ("docx", "xlsx", "pdf"):
        with pytest.raises(ParseError) as exc_info:
            parse_bytes(b"not a real file", kind=kind)
        assert exc_info.value.code == ErrorCode.CORRUPT_DOCUMENT

    with pytest.raises(ParseError) as oversized:
        parse_bytes(b"x" * 200, kind="txt", options=ParseOptions(max_bytes=100))
    assert oversized.value.code == ErrorCode.FILE_TOO_LARGE

    with pytest.raises(ParseError) as unsupported:
        parse_bytes(b"MZ", kind="exe")
    assert unsupported.value.code == ErrorCode.UNSUPPORTED_FORMAT

    class CsvParser:
        extensions = ("csv",)

        def check_capability(self, kind: str) -> ParserCapability:
            return ParserCapability(kind=kind, available=True)

        def parse(
            self,
            data: bytes,
            options: ParseOptions,
            *,
            kind: str,
            source_name: str = "",
        ) -> ParsedDocument:
            text = data.decode("utf-8").strip()
            return ParsedDocument(
                blocks=[
                    ParsedBlock(
                        text=text,
                        locator=Locator(
                            kind=LocatorKind.TEXT_LINES,
                            start_line=1,
                            end_line=len(text.splitlines()) or 1,
                        ),
                    )
                ],
                source_name=source_name,
                format=kind,
            )

    csv_file = tmp_path / "data.csv"
    csv_file.write_text("a,b\n1,2\n", encoding="utf-8", newline="\n")
    registry = ParserRegistry()
    registry.register(CsvParser())
    parsed = registry.parse_file(csv_file)
    assert parsed.format == "csv"
    assert parsed.blocks[0].text == "a,b\n1,2"

    # Also test top-level parse_file on a real markdown file.
    md_file = tmp_path / "note.md"
    md_file.write_text("# 标题\n\n正文\n", encoding="utf-8")
    assert parse_file(md_file).source_name == "note.md"
