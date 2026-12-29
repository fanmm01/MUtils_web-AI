"""Built-in format parsers and pluggable parser registry."""

from __future__ import annotations

from docloc.parsers.base import (
    FormatParser,
    OCRHook,
    ParseOptions,
    ParserCapability,
    read_limited,
)
from docloc.parsers.chm import ChmParser
from docloc.parsers.csv_parser import CsvParser
from docloc.parsers.doc import DocParser
from docloc.parsers.docx import DocxParser
from docloc.parsers.epub import EpubParser
from docloc.parsers.html import HtmlParser
from docloc.parsers.mhtml import MhtmlParser
from docloc.parsers.pdf import PdfParser
from docloc.parsers.pptx import PptxParser
from docloc.parsers.registry import ParserRegistry, detect_kind
from docloc.parsers.rst import RstParser
from docloc.parsers.rtf import RtfParser
from docloc.parsers.text import TextParser
from docloc.parsers.xls import XlsParser
from docloc.parsers.xlsx import XlsxParser

__all__ = [
    "ChmParser",
    "CsvParser",
    "DocParser",
    "DocxParser",
    "EpubParser",
    "FormatParser",
    "HtmlParser",
    "MhtmlParser",
    "OCRHook",
    "ParseOptions",
    "ParserCapability",
    "ParserRegistry",
    "PdfParser",
    "PptxParser",
    "RstParser",
    "RtfParser",
    "TextParser",
    "XlsParser",
    "XlsxParser",
    "detect_kind",
    "read_limited",
]
