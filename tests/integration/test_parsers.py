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
    _parse_xlsx,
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

    parsed = _parse_xlsx(buffer.getvalue())
    assert parsed.blocks[0].locator.sheet == "参数"
    assert parsed.blocks[0].locator.cell_range == "A1:B2"
    assert "host\t127.0.0.1" in parsed.blocks[0].text


async def test_reparsed_documents_keep_existing_revision_and_chunk_identity() -> None:
    from docx import Document
    from openpyxl import Workbook

    from kb_management.chunking import Chunker
    from qa_contracts.knowledge import ChunkProfile, Revision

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

    # These revision digests and chunk IDs were generated before extracting docloc.
    cases = (
        (
            "md", b"# Guide\n\n~~~python\n# comment\n\nx = 1\n~~~\n",
            "c44446aba61a4d8fde040b457c71ff4bbf31409decba83c5d44278c8db326244",
            [("# Guide", "Guide"), ("~~~python", "Guide"), ("# comment", "comment"),
             ("x = 1\n~~~", "comment")],
            "cc64db35b5a993ce343a4412f10087a05cb94d02d48c70ae9a0ab157a9577ea9",
        ),
        (
            "txt", "  café  \n".encode(),
            "4968ea4f4e30988c33a8d155cc4910caf8a1c189489c682f2f9938efb376409e",
            [("caf", None)],
            "08da06dccc3fa204aca18991531c9b2cd45ee4dea0d71d8fa334cecc67dd66cc",
        ),
        (
            "docx", word_buffer.getvalue(),
            "b5caff2d41c6cfcb93ab06b87043014a546b79dc6b3402c23f30859794cd096c",
            [("Section One", "Section One"), ("Word body", None), ("Label", "table 1")],
            "dfec84c59b1ff85fbbdfa6ab4eda446da7d2610552e41fdaf2033f12bb364506",
        ),
        (
            "xlsx", xlsx_buffer.getvalue(),
            "ec75c035114f0351a94606014410a46ea84795c8ca17fb7f7d5c3d257e4fa9e7",
            [("Header\nline one", None), ("Header\nline two", None)],
            "399e9ce50bb33901e59484ff59331e02a90262fd8a908b7976af424a3dfc3f15",
        ),
        (
            "pdf", pdf_buffer.getvalue(),
            "dbc73ebdf47d2772b85d43115a94bc73bc40854048f4ec9eb26bae154e2a25f2",
            [("native page two", None)],
            "ba0e7a07c5b2bacd1c0669cefeab4dc85f0e77c935e07bf5e44017184fb7fd57",
        ),
    )
    registry = _registry()
    chunker = Chunker()
    profile = ChunkProfile(target_tokens=50, overlap_tokens=0)
    for kind, data, expected_digest, expected_chunks, last_chunk_id in cases:
        parsed = await registry.parse(kind, io.BytesIO(data))
        revision = Revision(
            revision_id="rev",
            document_id="d",
            relative_path=f"test.{kind}",
            normalized_text="\n\n".join(block.text for block in parsed.blocks),
            diagnostics=parsed.diagnostics,
        )
        chunks = chunker.split(
            parsed, kb_id="kb", version_id="v", revision_id="rev", profile=profile
        )
        assert revision.digest() == f"sha256:{expected_digest}", kind
        assert [(chunk.text, chunk.locator.heading) for chunk in chunks] == expected_chunks, kind
        assert chunks[-1].chunk_id == last_chunk_id, kind
        assert [chunker.map_locator(chunk, parsed.blocks) for chunk in chunks] == [
            chunk.locator for chunk in chunks
        ], kind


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


async def test_legacy_doc_without_converter_reports_conversion_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(ParseFailure) as excinfo:
        await ParserRegistry().parse("doc", io.BytesIO(b"\xd0\xcf\x11\xe0"))
    assert excinfo.value.code == "CONVERSION_UNAVAILABLE"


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
