"""Built-in format parsers and pluggable registry."""

from __future__ import annotations

from docloc.parsers.base import FormatParser, OCRHook, ParseOptions, ParserCapability
from docloc.parsers.docx import DocxParser
from docloc.parsers.pdf import PdfParser
from docloc.parsers.registry import ParserRegistry, detect_kind
from docloc.parsers.text import TextParser
from docloc.parsers.xlsx import XlsxParser, col_letter

__all__ = [
    "DocxParser",
    "FormatParser",
    "OCRHook",
    "ParseOptions",
    "ParserCapability",
    "ParserRegistry",
    "PdfParser",
    "TextParser",
    "XlsxParser",
    "col_letter",
    "detect_kind",
]
