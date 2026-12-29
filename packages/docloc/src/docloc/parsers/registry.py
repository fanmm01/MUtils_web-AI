"""Format detection and pluggable parser dispatch."""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

from docloc.errors import ErrorCode, ParseError
from docloc.models import ParsedDocument
from docloc.parsers.base import FormatParser, OCRHook, ParseOptions, ParserCapability, read_limited
from docloc.parsers.chm import ChmParser
from docloc.parsers.csv_parser import CsvParser
from docloc.parsers.doc import DocParser
from docloc.parsers.docx import DocxParser
from docloc.parsers.epub import EpubParser
from docloc.parsers.html import HtmlParser
from docloc.parsers.mhtml import MhtmlParser
from docloc.parsers.pdf import PdfParser
from docloc.parsers.pptx import PptxParser
from docloc.parsers.rst import RstParser
from docloc.parsers.rtf import RtfParser
from docloc.parsers.text import TextParser
from docloc.parsers.xls import XlsParser
from docloc.parsers.xlsx import XlsxParser


def detect_kind(path: str | Path) -> str | None:
    """Return normalized lowercase file extension without leading dot, or None."""
    suffix = Path(path).suffix.lower().lstrip(".")
    return suffix or None


class ParserRegistry:
    """Dispatches files, streams, and bytes to registered format parsers."""

    def __init__(
        self,
        *,
        ocr_hook: OCRHook | None = None,
        default_options: ParseOptions | None = None,
        parsers: list[FormatParser] | None = None,
    ) -> None:
        self._default_options = default_options or ParseOptions()
        self._parsers: dict[str, FormatParser] = {}
        defaults: list[FormatParser] = (
            parsers
            if parsers is not None
            else [
                TextParser(),
                RstParser(),
                DocxParser(),
                DocParser(),
                RtfParser(),
                XlsxParser(),
                XlsParser(),
                CsvParser(),
                PptxParser(),
                HtmlParser(),
                MhtmlParser(),
                EpubParser(),
                ChmParser(),
                PdfParser(ocr_hook=ocr_hook),
            ]
        )
        for parser in defaults:
            self.register(parser)

    def register(self, parser: FormatParser) -> None:
        """Register (or replace) a parser for all of its declared extensions."""
        for ext in parser.extensions:
            normalized = ext.lower().lstrip(".")
            if not normalized:
                raise ValueError("parser extension must not be empty")
            self._parsers[normalized] = parser

    @property
    def supported_extensions(self) -> tuple[str, ...]:
        """Tuple of currently registered file extensions."""
        return tuple(self._parsers.keys())

    def capabilities(self) -> list[ParserCapability]:
        """Return honest runtime availability for every registered extension."""
        return [
            parser.check_capability(ext)
            for ext, parser in self._parsers.items()
        ]

    def parse_bytes(
        self,
        data: bytes,
        *,
        kind: str,
        source_name: str = "",
        options: ParseOptions | None = None,
    ) -> ParsedDocument:
        """Parse raw bytes using the parser registered for ``kind``."""
        normalized = kind.lower().lstrip(".")
        parser = self._parsers.get(normalized)
        if parser is None:
            raise ParseError(
                ErrorCode.UNSUPPORTED_FORMAT, f"no parser registered for .{normalized}"
            )
        resolved = options or self._default_options
        if len(data) > resolved.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, "file exceeds the configured size limit")
        return parser.parse(data, resolved, kind=normalized, source_name=source_name)

    def parse_stream(
        self,
        stream: BinaryIO,
        *,
        kind: str,
        source_name: str = "",
        options: ParseOptions | None = None,
    ) -> ParsedDocument:
        """Parse a binary stream with size-bound reading."""
        resolved = options or self._default_options
        data = read_limited(stream, resolved.max_bytes)
        return self.parse_bytes(data, kind=kind, source_name=source_name, options=resolved)

    def parse_file(
        self,
        path: str | Path,
        *,
        kind: str | None = None,
        options: ParseOptions | None = None,
    ) -> ParsedDocument:
        """Parse a local file by path, auto-detecting format from extension."""
        file_path = Path(path)
        resolved_kind = detect_kind(file_path) if kind is None else kind
        if not resolved_kind:
            raise ParseError(
                ErrorCode.UNSUPPORTED_FORMAT,
                f"could not determine file format for {file_path.name!r}",
            )
        resolved = options or self._default_options
        size = file_path.stat().st_size
        if size > resolved.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, "file exceeds the configured size limit")
        with file_path.open("rb") as stream:
            return self.parse_stream(
                stream,
                kind=resolved_kind,
                source_name=file_path.name,
                options=resolved,
            )


__all__ = ["ParserRegistry", "detect_kind"]
