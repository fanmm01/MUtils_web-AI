"""Document parsing and structure-aware chunking with original source locators."""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO, Literal

from docloc.chunking import Chunker, build_search_passages, count_tokens, verify_locator
from docloc.errors import ErrorCode, ParseError, ProvenanceError
from docloc.models import (
    Chunk,
    ChunkOptions,
    Locator,
    LocatorKind,
    ParsedBlock,
    ParsedDocument,
    TableRow,
)
from docloc.parsers import (
    DocxParser,
    FormatParser,
    OCRHook,
    ParseOptions,
    ParserCapability,
    ParserRegistry,
    PdfParser,
    TextParser,
    XlsxParser,
    detect_kind,
)
from docloc.preview import (
    ContextLine,
    ContextWindow,
    ProjectionMatch,
    ReadingContext,
    ReadingProjection,
    build_reading_projection,
    extract_context_window,
    locate_chunk_in_projection,
    normalize_text,
)

__version__ = "0.1.1"


def parse_file(
    path: str | Path,
    *,
    kind: str | None = None,
    options: ParseOptions | None = None,
    ocr_hook: OCRHook | None = None,
) -> ParsedDocument:
    """Parse a local file into located blocks."""
    registry = ParserRegistry(ocr_hook=ocr_hook)
    return registry.parse_file(path, kind=kind, options=options)


def parse_bytes(
    data: bytes,
    *,
    kind: str,
    source_name: str = "",
    options: ParseOptions | None = None,
    ocr_hook: OCRHook | None = None,
) -> ParsedDocument:
    """Parse raw bytes of a known format into located blocks."""
    registry = ParserRegistry(ocr_hook=ocr_hook)
    return registry.parse_bytes(data, kind=kind, source_name=source_name, options=options)


def parse_stream(
    stream: BinaryIO,
    *,
    kind: str,
    source_name: str = "",
    options: ParseOptions | None = None,
    ocr_hook: OCRHook | None = None,
) -> ParsedDocument:
    """Parse a binary stream of a known format into located blocks."""
    registry = ParserRegistry(ocr_hook=ocr_hook)
    return registry.parse_stream(stream, kind=kind, source_name=source_name, options=options)


def chunk_document(
    document: ParsedDocument,
    *,
    options: ChunkOptions | None = None,
    target_tokens: int | None = None,
    overlap_tokens: int | None = None,
    min_word_ratio: float | None = None,
    table_mode: Literal["row", "budget"] | None = None,
    document_id: str | None = None,
) -> list[Chunk]:
    """Split a parsed document into structure-aware, located chunks."""
    if options is None:
        base = ChunkOptions()
        resolved = ChunkOptions(
            target_tokens=base.target_tokens if target_tokens is None else target_tokens,
            overlap_tokens=base.overlap_tokens if overlap_tokens is None else overlap_tokens,
            min_word_ratio=base.min_word_ratio if min_word_ratio is None else min_word_ratio,
            table_mode=base.table_mode if table_mode is None else table_mode,
        )
    else:
        resolved = options
    return Chunker().split(document, resolved, document_id=document_id)


def parse_and_chunk(
    path: str | Path,
    *,
    kind: str | None = None,
    parse_options: ParseOptions | None = None,
    chunk_options: ChunkOptions | None = None,
    target_tokens: int | None = None,
    overlap_tokens: int | None = None,
    min_word_ratio: float | None = None,
    table_mode: Literal["row", "budget"] | None = None,
    document_id: str | None = None,
    ocr_hook: OCRHook | None = None,
) -> tuple[ParsedDocument, list[Chunk]]:
    """Parse a file and immediately split it into located chunks."""
    doc = parse_file(path, kind=kind, options=parse_options, ocr_hook=ocr_hook)
    chunks = chunk_document(
        doc,
        options=chunk_options,
        target_tokens=target_tokens,
        overlap_tokens=overlap_tokens,
        min_word_ratio=min_word_ratio,
        table_mode=table_mode,
        document_id=document_id,
    )
    return doc, chunks


__all__ = [
    "Chunk",
    "ChunkOptions",
    "Chunker",
    "ContextLine",
    "ContextWindow",
    "DocxParser",
    "ErrorCode",
    "FormatParser",
    "Locator",
    "LocatorKind",
    "OCRHook",
    "ParseError",
    "ParseOptions",
    "ParsedBlock",
    "ParsedDocument",
    "ParserCapability",
    "ParserRegistry",
    "PdfParser",
    "ProjectionMatch",
    "ProvenanceError",
    "ReadingContext",
    "ReadingProjection",
    "TableRow",
    "TextParser",
    "XlsxParser",
    "__version__",
    "build_reading_projection",
    "build_search_passages",
    "chunk_document",
    "count_tokens",
    "detect_kind",
    "extract_context_window",
    "locate_chunk_in_projection",
    "normalize_text",
    "parse_and_chunk",
    "parse_bytes",
    "parse_file",
    "parse_stream",
    "verify_locator",
]
