"""Format parsers with honest, per-file diagnostics.

Supported kinds: ``md``/``txt`` (line locators), ``docx`` (paragraph/table
locators), ``xlsx``/``xls`` (sheet + cell range), ``pdf`` (real page numbers).
``doc`` is read through a controlled LibreOffice conversion; when no converter
is available the file fails with ``CONVERSION_UNAVAILABLE`` instead of pretending
to be empty. A PDF without a text layer reports ``needs_ocr`` and fails with
``OCR_REQUIRED`` unless OCR is explicitly enabled and available; it never turns
into an empty success.
"""

from __future__ import annotations

import asyncio
import codecs
import io
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, BinaryIO

from qa_contracts.knowledge import Locator, ParsedBlock, ParsedDocument

if TYPE_CHECKING:
    from pypdfium2 import PdfPage

SUPPORTED_EXTENSIONS: tuple[str, ...] = ("md", "txt", "doc", "docx", "xls", "xlsx", "pdf")

_TEXT_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030")
_PDFIUM_LOCK = Lock()  # PDFium calls must be serialized across threads.


class ParseFailure(Exception):
    """A single file could not be parsed; the message is safe for clients."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(slots=True)
class ParseOptions:
    max_bytes: int = 200 * 1024 * 1024
    ocr_enabled: bool = False
    conversion_timeout_seconds: int = 60
    diagnostics: list[str] = field(default_factory=list)
    ocr_language: str = "eng"


@dataclass(slots=True)
class ParserCapability:
    kind: str
    available: bool
    diagnostic: str = ""


def detect_kind(relative_path: str) -> str | None:
    suffix = Path(relative_path).suffix.lower().lstrip(".")
    return suffix or None


def _decode(data: bytes) -> tuple[str, str]:
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encodings = ("utf-32",)
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encodings = ("utf-16",)
    else:
        encodings = _TEXT_ENCODINGS
    for encoding in encodings:
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    raise ParseFailure("UNSUPPORTED_ENCODING", "text encoding could not be detected")


def _line_blocks(text: str, kind: str) -> list[ParsedBlock]:
    """Group lines into blocks; a Markdown heading always starts a new block."""
    blocks: list[ParsedBlock] = []
    start: int | None = None
    heading: str | None = None
    buffer: list[str] = []

    def flush(end: int) -> None:
        nonlocal start, buffer
        if start is not None and buffer:
            body = "\n".join(buffer).strip()
            if body:
                blocks.append(
                    ParsedBlock(
                        text=body,
                        locator=Locator(
                            kind=("markdown_lines" if kind == "md" else "text_lines"),
                            start_line=start,
                            end_line=end,
                            heading=heading,
                        ),
                        heading=heading,
                    )
                )
        start, buffer = None, []

    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            flush(max(start or number - 1, number - 1))
            continue
        if kind == "md" and stripped.startswith("#"):
            flush(number - 1)
            heading = stripped.lstrip("#").strip() or None
            start = number
            buffer = [line]
            continue
        if start is None:
            start = number
        buffer.append(line)
    flush(len(text.splitlines()))
    return blocks


class TextParser:
    async def parse(self, stream: BinaryIO, options: ParseOptions, kind: str) -> ParsedDocument:
        data = stream.read()
        if len(data) > options.max_bytes:
            raise ParseFailure("FILE_TOO_LARGE", "file exceeds the configured size limit")
        text, encoding = _decode(data)
        # The block text is stripped and blank lines are joined for indexing.
        # Keep a separate reading projection that preserves the decoded file's
        # own line structure; it never enters Revision.digest or chunk identity.
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        return ParsedDocument(
            blocks=_line_blocks(text, kind),
            diagnostics=[f"decoded as {encoding}"],
            reading_text=normalized,
            reading_format="markdown" if kind == "md" else "text",
        )


class WordParser:
    async def parse(self, stream: BinaryIO, options: ParseOptions) -> ParsedDocument:
        data = stream.read()
        if len(data) > options.max_bytes:
            raise ParseFailure("FILE_TOO_LARGE", "file exceeds the configured size limit")
        try:
            from docx import Document
            from docx.table import Table
            from docx.text.paragraph import Paragraph
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise ParseFailure("PARSER_UNAVAILABLE", "python-docx is not installed") from exc
        try:
            document = Document(io.BytesIO(data))
        except Exception as exc:
            raise ParseFailure("CORRUPT_DOCUMENT", "Word document could not be opened") from exc
        blocks: list[ParsedBlock] = []
        paragraph_index = 0
        table_index = 0
        for item in document.iter_inner_content():
            if isinstance(item, Paragraph):
                text = item.text.strip()
                if text:
                    style = (item.style.name if item.style is not None else "") or ""
                    blocks.append(
                        ParsedBlock(
                            text=text,
                            locator=Locator(
                                kind="word_paragraph", paragraph=paragraph_index,
                                heading=text if style.lower().startswith("heading") else None,
                            ),
                            heading=text if style.lower().startswith("heading") else None,
                        )
                    )
                paragraph_index += 1
            elif isinstance(item, Table):
                rows = [
                    "\t".join(cell.text.strip().replace("\n", " ") for cell in row.cells)
                    for row in item.rows
                ]
                text = "\n".join(row for row in rows if row.strip())
                if text:
                    blocks.append(
                        ParsedBlock(
                            text=text,
                            locator=Locator(
                                kind="word_table", paragraph=table_index,
                                heading=f"table {table_index + 1}",
                            ),
                        )
                    )
                table_index += 1
        return ParsedDocument(blocks=blocks, diagnostics=["parsed docx paragraphs and tables"])


class ExcelParser:
    async def parse(self, stream: BinaryIO, options: ParseOptions) -> ParsedDocument:
        data = stream.read()
        if len(data) > options.max_bytes:
            raise ParseFailure("FILE_TOO_LARGE", "file exceeds the configured size limit")
        if data[:4] == b"\xd0\xcf\x11\xe0":
            return _parse_xls(data)
        return _parse_xlsx(data)


def _col(index: int) -> str:
    name = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def _sheet_blocks(sheets: list[tuple[str, list[list[str]]]]) -> list[ParsedBlock]:
    blocks: list[ParsedBlock] = []
    for sheet, rows in sheets:
        populated = [(number, row) for number, row in enumerate(rows) if any(row)]
        if not populated:
            continue
        width = max(len(row) for _, row in populated)
        first = populated[0][0] + 1
        last = populated[-1][0] + 1
        text = "\n".join("\t".join(row).rstrip() for _, row in populated)
        blocks.append(
            ParsedBlock(
                text=text,
                locator=Locator(
                    kind="excel_range", sheet=sheet,
                    cell_range=f"A{first}:{_col(width - 1)}{last}",
                ),
                heading=sheet,
            )
        )
    return blocks


def _parse_xlsx(data: bytes) -> ParsedDocument:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise ParseFailure("PARSER_UNAVAILABLE", "openpyxl is not installed") from exc
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise ParseFailure("CORRUPT_DOCUMENT", "Excel workbook could not be opened") from exc
    sheets: list[tuple[str, list[list[str]]]] = []
    for sheet in workbook.worksheets:
        rows = []
        for row in sheet.iter_rows(values_only=True):
            rows.append(["" if value is None else str(value) for value in row])
        sheets.append((sheet.title, rows))
    workbook.close()
    return ParsedDocument(blocks=_sheet_blocks(sheets), diagnostics=["read cached cell values"])


def _parse_xls(data: bytes) -> ParsedDocument:
    try:
        import xlrd
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise ParseFailure("PARSER_UNAVAILABLE", "xlrd is not installed") from exc
    try:
        workbook = xlrd.open_workbook(file_contents=data, on_demand=True)
    except Exception as exc:
        raise ParseFailure("CORRUPT_DOCUMENT", "legacy Excel workbook could not be opened") from exc
    sheets: list[tuple[str, list[list[str]]]] = []
    for index in range(workbook.nsheets):
        sheet = workbook.sheet_by_index(index)
        rows = [
            ["" if sheet.cell_value(row, col) is None else str(sheet.cell_value(row, col))
             for col in range(sheet.ncols)]
            for row in range(sheet.nrows)
        ]
        sheets.append((sheet.name, rows))
    return ParsedDocument(blocks=_sheet_blocks(sheets), diagnostics=["read legacy xls cells"])


class PDFParser:
    def __init__(self, ocr: OCRAdapter | None = None) -> None:
        self._ocr = ocr or OCRAdapter()

    async def parse(self, stream: BinaryIO, options: ParseOptions) -> ParsedDocument:
        data = stream.read()
        if len(data) > options.max_bytes:
            raise ParseFailure("FILE_TOO_LARGE", "file exceeds the configured size limit")
        try:
            from pypdf import PdfReader
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise ParseFailure("PARSER_UNAVAILABLE", "pypdf is not installed") from exc
        try:
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                try:
                    unlocked = reader.decrypt("")
                except Exception as exc:
                    raise ParseFailure("ENCRYPTED_DOCUMENT", "PDF requires a password") from exc
                if not unlocked:
                    raise ParseFailure("ENCRYPTED_DOCUMENT", "PDF requires a password")
            pages: list[ParsedBlock] = []
            empty_pages: list[int] = []
            for number, page in enumerate(reader.pages, start=1):
                text = (page.extract_text() or "").strip()
                if not text:
                    empty_pages.append(number)
                    continue
                pages.append(
                    ParsedBlock(text=text, locator=Locator(kind="pdf_page", page=number))
                )
        except ParseFailure:
            raise
        except Exception as exc:
            raise ParseFailure("CORRUPT_DOCUMENT", "PDF could not be opened") from exc
        diagnostics = [f"{len(reader.pages)} page(s) read"]
        unresolved = len(empty_pages)
        if empty_pages:
            diagnostics.append(f"{len(empty_pages)} page(s) have no text layer")
            if options.ocr_enabled:
                try:
                    recognized = await self._ocr.extract(
                        io.BytesIO(data), options, page_numbers=empty_pages
                    )
                except ParseFailure as failure:
                    if not pages:
                        raise
                    diagnostics.append(f"{failure.code}: {failure.message}")
                else:
                    pages.extend(recognized)
                    pages.sort(key=lambda block: block.locator.page or 0)
                    unresolved -= len(recognized)
                    diagnostics.append(f"OCR extracted text from {len(recognized)} page(s)")
                    if unresolved:
                        diagnostics.append(f"{unresolved} page(s) yielded no OCR text")
                    if not pages:
                        raise ParseFailure("OCR_NO_TEXT", "OCR did not recognize any PDF text")
            elif not pages:
                raise ParseFailure(
                    "OCR_REQUIRED", "the PDF has no text layer; enable OCR explicitly"
                )
        return ParsedDocument(blocks=pages, diagnostics=diagnostics, needs_ocr=bool(unresolved))


class OCRAdapter:
    """Recognize rendered PDF pages with a local Tesseract process."""

    def check_dependencies(self) -> ParserCapability:
        if shutil.which("tesseract") is None:
            return ParserCapability("ocr", available=False, diagnostic="tesseract is not on PATH")
        return ParserCapability("ocr", available=True)

    async def extract(
        self, stream: BinaryIO, options: ParseOptions, *, page_numbers: list[int] | None = None
    ) -> list[ParsedBlock]:
        binary = shutil.which("tesseract")
        if binary is None:
            raise ParseFailure("OCR_UNAVAILABLE", "Tesseract is not on the worker PATH")
        data = stream.read(options.max_bytes + 1)
        if len(data) > options.max_bytes:
            raise ParseFailure("FILE_TOO_LARGE", "file exceeds the configured size limit")
        return await asyncio.to_thread(self._extract, data, options, binary, page_numbers)

    @staticmethod
    def _extract(
        data: bytes, options: ParseOptions, binary: str, page_numbers: list[int] | None
    ) -> list[ParsedBlock]:
        try:
            import pypdfium2
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise ParseFailure("OCR_UNAVAILABLE", "PDFium is not installed") from exc

        try:
            languages = subprocess.run(
                [binary, "--list-langs"], capture_output=True, check=True,
                timeout=options.conversion_timeout_seconds,
            ).stdout.decode("utf-8", errors="replace").splitlines()
        except subprocess.TimeoutExpired as exc:
            raise ParseFailure("OCR_TIMEOUT", "checking Tesseract languages timed out") from exc
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ParseFailure(
                "OCR_UNAVAILABLE", "Tesseract language data could not be checked"
            ) from exc
        if not set(options.ocr_language.split("+")).issubset(languages):
            raise ParseFailure("OCR_UNAVAILABLE", "configured Tesseract language data is missing")

        try:
            with _PDFIUM_LOCK:
                document = pypdfium2.PdfDocument(data)
                numbers = page_numbers if page_numbers is not None else range(1, len(document) + 1)
        except pypdfium2.PdfiumError as exc:
            raise ParseFailure("OCR_RENDER_FAILED", "PDF could not be opened for OCR") from exc
        blocks: list[ParsedBlock] = []
        try:
            for number in numbers:
                try:
                    with _PDFIUM_LOCK:
                        image = _render_ocr_page(document[number - 1])
                except pypdfium2.PdfiumError as exc:
                    raise ParseFailure(
                        "OCR_RENDER_FAILED", f"could not render page {number}"
                    ) from exc
                try:
                    result = subprocess.run(
                        [binary, "stdin", "stdout", "-l", options.ocr_language],
                        input=image, capture_output=True, check=True,
                        timeout=options.conversion_timeout_seconds,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise ParseFailure("OCR_TIMEOUT", f"OCR timed out on page {number}") from exc
                except OSError as exc:
                    raise ParseFailure("OCR_UNAVAILABLE", "Tesseract could not be started") from exc
                except subprocess.CalledProcessError as exc:
                    raise ParseFailure(
                        "OCR_FAILED",
                        f"OCR failed on page {number}; check Tesseract and its language data",
                    ) from exc
                text = result.stdout.decode("utf-8", errors="replace").strip()
                if text:
                    blocks.append(
                        ParsedBlock(text=text, locator=Locator(kind="pdf_page", page=number))
                    )
        finally:
            with _PDFIUM_LOCK:
                document.close()
        return blocks


def _render_ocr_page(page: PdfPage) -> bytes:
    """Render at up to 300 DPI and cap raster size in either dimension."""
    try:
        scale = min(300 / 72, 4096 / max(page.get_size()))
        bitmap = page.render(scale=scale, grayscale=True)
        try:
            # PGM encodes rows without PDFium's optional stride padding.
            pixels = bytes(bitmap.buffer)
            rows = (
                pixels[start:start + bitmap.width]
                for start in range(0, bitmap.stride * bitmap.height, bitmap.stride)
            )
            return f"P5\n{bitmap.width} {bitmap.height}\n255\n".encode("ascii") + b"".join(rows)
        finally:
            bitmap.close()
    finally:
        page.close()


class LegacyWordAdapter:
    """Convert ``.doc`` with a controlled, timeout-bound LibreOffice process."""

    def check_dependencies(self) -> ParserCapability:
        binary = self._binary()
        return ParserCapability(
            "doc", available=binary is not None,
            diagnostic="" if binary else "LibreOffice (soffice) is not on PATH",
        )

    def convert(self, data: bytes, options: ParseOptions) -> bytes:
        if len(data) > options.max_bytes:
            raise ParseFailure("FILE_TOO_LARGE", "file exceeds the configured size limit")
        binary = self._binary()
        if binary is None:
            raise ParseFailure(
                "CONVERSION_UNAVAILABLE", ".doc requires a local LibreOffice converter"
            )
        with tempfile.TemporaryDirectory(prefix="qa-doc-") as workdir:
            source = Path(workdir) / "input.doc"
            source.write_bytes(data)
            profile = (Path(workdir) / "profile").as_uri()
            try:
                subprocess.run(
                    [binary, f"-env:UserInstallation={profile}", "--headless",
                     "--convert-to", "docx", "--outdir", workdir, str(source)],
                    cwd=workdir,
                    check=True,
                    timeout=options.conversion_timeout_seconds,
                    capture_output=True,
                )
            except subprocess.TimeoutExpired as exc:
                raise ParseFailure("CONVERSION_TIMEOUT", "document conversion timed out") from exc
            except subprocess.CalledProcessError as exc:
                raise ParseFailure("CONVERSION_FAILED", "document conversion failed") from exc
            except OSError as exc:
                raise ParseFailure(
                    "CONVERSION_UNAVAILABLE", "LibreOffice could not be started"
                ) from exc
            converted = Path(workdir) / "input.docx"
            if not converted.is_file():
                raise ParseFailure("CONVERSION_FAILED", "converter produced no document")
            return converted.read_bytes()

    @staticmethod
    def _binary() -> str | None:
        return shutil.which("soffice.com") or shutil.which("soffice") or shutil.which("libreoffice")


class ParserRegistry:
    def __init__(
        self,
        *,
        ocr: OCRAdapter | None = None,
        legacy_word: LegacyWordAdapter | None = None,
        default_options: ParseOptions | None = None,
    ) -> None:
        self._text = TextParser()
        self._word = WordParser()
        self._excel = ExcelParser()
        self._ocr = ocr or OCRAdapter()
        self._pdf = PDFParser(self._ocr)
        self._legacy_word = legacy_word or LegacyWordAdapter()
        self._default_options = default_options or ParseOptions()

    def capabilities(self) -> list[ParserCapability]:
        document = self._legacy_word.check_dependencies()
        return [
            ParserCapability("md", available=True),
            ParserCapability("txt", available=True),
            ParserCapability("docx", available=True),
            ParserCapability("xlsx", available=True),
            ParserCapability("xls", available=True),
            ParserCapability("pdf", available=True),
            ParserCapability("doc", available=document.available, diagnostic=document.diagnostic),
            self._ocr.check_dependencies(),
        ]

    async def parse(
        self, kind: str, stream: BinaryIO, options: ParseOptions | None = None
    ) -> ParsedDocument:
        resolved = options or self._default_options
        if kind in {"md", "txt"}:
            return await self._text.parse(stream, resolved, kind)
        if kind == "docx":
            return await self._word.parse(stream, resolved)
        if kind == "xlsx" or kind == "xls":
            return await self._excel.parse(stream, resolved)
        if kind == "pdf":
            return await self._pdf.parse(stream, resolved)
        if kind == "doc":
            data = stream.read(resolved.max_bytes + 1)
            converted = await asyncio.to_thread(self._legacy_word.convert, data, resolved)
            parsed = await self._word.parse(io.BytesIO(converted), resolved)
            parsed.diagnostics.append(
                "positions map to the converted document, not the .doc binary"
            )
            return parsed
        raise ParseFailure("UNSUPPORTED_FORMAT", f"no parser for .{kind}")
