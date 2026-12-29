"""Format parsers with honest, per-file diagnostics delegated to ``docloc``.

All 19 document/e-book/help extensions (``md``, ``markdown``, ``txt``, ``rst``,
``docx``, ``doc``, ``rtf``, ``xlsx``, ``xls``, ``csv``, ``tsv``, ``pptx``,
``html``, ``htm``, ``mht``, ``mhtml``, ``epub``, ``chm``, ``pdf``) are parsed in
pure Python via the workspace ``docloc`` library (Word 97–2003 ``.doc`` natively;
Word 6.0/95 ``.doc`` falls back to LibreOffice when installed),
while YAML-frontmatter/wikilink Markdown and source-code files remain handled by
``personal_formats``. PDFs without a text layer report ``needs_ocr`` and fail
with ``OCR_REQUIRED`` unless OCR is explicitly enabled and available.
"""

from __future__ import annotations

import asyncio
import io
import math
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, BinaryIO

import docloc
from docloc.parsers.base import read_limited
from docloc.parsers.text import decode_text
from qa_contracts.knowledge import Locator, ParsedBlock, ParsedDocument, TableRow

from .personal_formats import CODE_LANGUAGES, code_document, markdown_document

if TYPE_CHECKING:
    from pypdfium2 import PdfPage

_DOCLOC_EXTENSIONS: tuple[str, ...] = docloc.ParserRegistry().supported_extensions
_CODE_EXTENSIONS: tuple[str, ...] = tuple(CODE_LANGUAGES)
SUPPORTED_EXTENSIONS: tuple[str, ...] = (*_DOCLOC_EXTENSIONS, *_CODE_EXTENSIONS)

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
    ocr_language: str = "eng"


@dataclass(slots=True)
class ParserCapability:
    kind: str
    available: bool
    diagnostic: str = ""


def detect_kind(relative_path: str) -> str | None:
    return docloc.detect_kind(relative_path)


def _to_contract_locator(loc: docloc.Locator) -> Locator:
    if loc.kind == docloc.LocatorKind.WORD_TABLE:
        # Preserve legacy contract convention where WORD_TABLE stores table index in paragraph.
        paragraph, table = loc.table, None
    else:
        paragraph, table = loc.paragraph, loc.table
    return Locator(
        kind=loc.kind.value,
        start_line=loc.start_line,
        end_line=loc.end_line,
        page=loc.page,
        sheet=loc.sheet,
        cell_range=loc.cell_range,
        paragraph=paragraph,
        table=table,
        heading=loc.heading,
    )


def _to_contract_document(doc: docloc.ParsedDocument) -> ParsedDocument:
    return ParsedDocument(
        blocks=[
            ParsedBlock(
                text=block.text,
                locator=_to_contract_locator(block.locator),
                heading=block.heading,
                rows=(
                    [
                        TableRow(row_number=row.row_number, cells=list(row.cells))
                        for row in block.rows
                    ]
                    if block.rows is not None
                    else None
                ),
            )
            for block in doc.blocks
        ],
        diagnostics=list(doc.diagnostics),
        needs_ocr=doc.needs_ocr,
        reading_text=doc.reading_text,
        reading_format=doc.reading_format,
    )


def _call_docloc[T](fn: Callable[..., T], *args: object, **kwargs: object) -> T:
    try:
        return fn(*args, **kwargs)
    except docloc.ParseError as exc:
        raise ParseFailure(exc.code.value, exc.message) from exc


class TextParser:
    """Parse Markdown/text via ``docloc`` while preserving frontmatter/wikilink notes."""

    async def parse(
        self,
        stream: BinaryIO,
        options: ParseOptions,
        kind: str,
        *,
        source_name: str = "",
    ) -> ParsedDocument:
        data = _call_docloc(read_limited, stream, options.max_bytes)
        d_opts = docloc.ParseOptions(max_bytes=options.max_bytes)
        is_markdown = kind in {"md", "markdown"}
        if is_markdown:
            text, encoding = _call_docloc(decode_text, data, d_opts)
            normalized = text.replace("\r\n", "\n").replace("\r", "\n")
            if normalized.split("\n", 1)[0].rstrip() == "---" or "[[" in normalized:
                parsed = markdown_document(normalized)
                parsed.diagnostics.append(f"decoded as {encoding}")
                return parsed
        parsed_doc = _call_docloc(
            docloc.TextParser().parse, data, d_opts, kind=kind, source_name=source_name
        )
        return _to_contract_document(parsed_doc)


class PDFParser:
    def __init__(self, ocr: OCRAdapter | None = None) -> None:
        self._ocr = ocr or OCRAdapter()
        self._delegate = docloc.PdfParser()

    async def parse(
        self, stream: BinaryIO, options: ParseOptions, *, source_name: str = ""
    ) -> ParsedDocument:
        data = _call_docloc(read_limited, stream, options.max_bytes)
        parsed = _call_docloc(
            self._delegate.parse,
            data,
            docloc.ParseOptions(max_bytes=options.max_bytes, fail_on_ocr_required=False),
            source_name=source_name,
        )
        contract_doc = _to_contract_document(parsed)
        pages = list(contract_doc.blocks)
        empty_pages = list(parsed.empty_pages)
        diagnostics = list(contract_doc.diagnostics)
        unresolved = len(empty_pages)
        if empty_pages:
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
        data = _call_docloc(read_limited, stream, options.max_bytes)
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
        width, height = page.get_size()
        if (
            not math.isfinite(width)
            or not math.isfinite(height)
            or width <= 0
            or height <= 0
        ):
            raise ParseFailure("OCR_RENDER_FAILED", "PDF page has non-positive dimensions")
        scale = min(300 / 72, 4096 / max(width, height))
        bitmap = page.render(scale=scale, grayscale=True)
        try:
            if bitmap.width <= 0 or bitmap.height <= 0 or bitmap.stride <= 0:
                raise ParseFailure("OCR_RENDER_FAILED", "PDF page rendered an empty bitmap")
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
    """Optional LibreOffice fallback for pre-Word-97 (.doc) binaries when installed."""

    def is_available(self) -> bool:
        return self._binary() is not None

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
        self._ocr = ocr or OCRAdapter()
        self._pdf = PDFParser(self._ocr)
        self._legacy_word = legacy_word or LegacyWordAdapter()
        self._docloc = docloc.ParserRegistry()
        self._default_options = default_options or ParseOptions()

    def capabilities(self) -> list[ParserCapability]:
        docloc_caps = {cap.kind: cap for cap in self._docloc.capabilities()}
        return [
            *(
                ParserCapability(
                    kind,
                    available=docloc_caps[kind].available,
                    diagnostic=docloc_caps[kind].diagnostic,
                )
                for kind in _DOCLOC_EXTENSIONS
                if kind in docloc_caps
            ),
            self._ocr.check_dependencies(),
            *(ParserCapability(kind, available=True) for kind in _CODE_EXTENSIONS),
        ]

    async def parse(
        self,
        kind: str,
        stream: BinaryIO,
        options: ParseOptions | None = None,
        *,
        source_name: str = "",
    ) -> ParsedDocument:
        resolved = options or self._default_options
        normalized = kind.lower().lstrip(".")
        if normalized in {"md", "markdown", "txt"}:
            return await self._text.parse(
                stream, resolved, normalized, source_name=source_name
            )
        if normalized == "pdf":
            return await self._pdf.parse(stream, resolved, source_name=source_name)
        if normalized == "doc":
            data = _call_docloc(read_limited, stream, resolved.max_bytes)
            d_opts = docloc.ParseOptions(max_bytes=resolved.max_bytes)
            try:
                parsed = await asyncio.to_thread(
                    self._docloc.parse_bytes,
                    data,
                    kind="doc",
                    source_name=source_name,
                    options=d_opts,
                )
                return _to_contract_document(parsed)
            except docloc.ParseError as exc:
                if exc.code == docloc.ErrorCode.UNSUPPORTED_FORMAT:
                    if self._legacy_word.is_available():
                        converted = await asyncio.to_thread(
                            self._legacy_word.convert, data, resolved
                        )
                        fallback = _call_docloc(
                            self._docloc.parse_bytes,
                            converted,
                            kind="docx",
                            source_name=source_name,
                            options=d_opts,
                        )
                        contract_doc = _to_contract_document(fallback)
                        contract_doc.diagnostics.append(
                            "positions map to the converted document, not the .doc binary"
                        )
                        return contract_doc
                    raise ParseFailure(
                        "CONVERSION_UNAVAILABLE",
                        "Word 6.0/95 .doc requires a local LibreOffice converter",
                    ) from exc
                raise ParseFailure(exc.code.value, exc.message) from exc
        if normalized in _DOCLOC_EXTENSIONS:
            data = _call_docloc(read_limited, stream, resolved.max_bytes)
            d_opts = docloc.ParseOptions(max_bytes=resolved.max_bytes)
            parsed = await asyncio.to_thread(
                _call_docloc,
                self._docloc.parse_bytes,
                data,
                kind=normalized,
                source_name=source_name,
                options=d_opts,
            )
            return _to_contract_document(parsed)
        if normalized in CODE_LANGUAGES:
            data = _call_docloc(read_limited, stream, resolved.max_bytes)
            d_opts = docloc.ParseOptions(max_bytes=resolved.max_bytes)
            text, encoding = _call_docloc(decode_text, data, d_opts)
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            parsed_code = code_document(text, normalized)
            parsed_code.diagnostics.append(f"decoded as {encoding}")
            return parsed_code
        raise ParseFailure("UNSUPPORTED_FORMAT", f"no parser for .{normalized}")
