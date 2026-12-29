"""Zero-dependency core data models for located documents and chunks."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

ATX_HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
MAX_HEADING_CHARS = 256


class LocatorKind(StrEnum):
    """Coordinate system used to trace a block or chunk back to its source."""

    MARKDOWN_LINES = "markdown_lines"
    TEXT_LINES = "text_lines"
    WORD_PARAGRAPH = "word_paragraph"
    WORD_TABLE = "word_table"
    EXCEL_RANGE = "excel_range"
    PDF_PAGE = "pdf_page"
    SLIDE_PAGE = "slide_page"
    SLIDE_TABLE = "slide_table"
    HTML_BLOCK = "html_block"
    HTML_TABLE = "html_table"
    EPUB_SECTION = "epub_section"
    EPUB_TABLE = "epub_table"
    HELP_TOPIC = "help_topic"
    HELP_TABLE = "help_table"


TABLE_LOCATOR_KINDS: frozenset[LocatorKind] = frozenset(
    {
        LocatorKind.WORD_TABLE,
        LocatorKind.EXCEL_RANGE,
        LocatorKind.SLIDE_TABLE,
        LocatorKind.HTML_TABLE,
        LocatorKind.EPUB_TABLE,
        LocatorKind.HELP_TABLE,
    }
)


@dataclass(frozen=True, slots=True)
class Locator:
    """Traceable original position. Never invent coordinates a format lacks."""

    kind: LocatorKind
    start_line: int | None = None
    end_line: int | None = None
    page: int | None = None
    sheet: str | None = None
    cell_range: str | None = None
    paragraph: int | None = None
    table: int | None = None
    heading: str | None = None
    char_start: int | None = None
    char_end: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, LocatorKind):
            object.__setattr__(self, "kind", LocatorKind(self.kind))
        for field_name, minimum in (
            ("start_line", 1),
            ("end_line", 1),
            ("page", 1),
            ("paragraph", 0),
            ("table", 0),
            ("char_start", 0),
            ("char_end", 0),
        ):
            value = getattr(self, field_name)
            if value is not None:
                _check_int(value, field_name, minimum=minimum)
        if (
            self.start_line is not None
            and self.end_line is not None
            and self.end_line < self.start_line
        ):
            raise ValueError("end_line must be >= start_line")
        if (
            self.char_start is not None
            and self.char_end is not None
            and self.char_end < self.char_start
        ):
            raise ValueError("char_end must be >= char_start")
        if self.sheet is not None and not self.sheet.strip():
            raise ValueError("sheet must not be blank")
        if self.cell_range is not None and not self.cell_range.strip():
            raise ValueError("cell_range must not be blank")

    def format_label(self) -> str:
        """Render a concise human-readable source citation label."""
        if self.kind in {LocatorKind.MARKDOWN_LINES, LocatorKind.TEXT_LINES}:
            if self.start_line is not None:
                if self.end_line is not None and self.end_line != self.start_line:
                    return f"L{self.start_line}-L{self.end_line}"
                return f"L{self.start_line}"
        elif self.kind == LocatorKind.PDF_PAGE and self.page is not None:
            return f"p.{self.page}"
        elif self.kind == LocatorKind.SLIDE_PAGE and self.page is not None:
            return f"Slide {self.page}"
        elif self.kind == LocatorKind.SLIDE_TABLE:
            if self.page is not None and self.table is not None:
                return f"Slide {self.page} Table {self.table + 1}"
            if self.page is not None:
                return f"Slide {self.page}"
            if self.table is not None:
                return f"Table {self.table + 1}"
        elif self.kind == LocatorKind.EXCEL_RANGE:
            if self.sheet and self.cell_range:
                return f"{self.sheet}!{self.cell_range}"
            if self.sheet:
                return self.sheet
            if self.cell_range:
                return self.cell_range
        elif self.kind in {LocatorKind.WORD_PARAGRAPH, LocatorKind.HTML_BLOCK} and (
            self.paragraph is not None
        ):
            return f"¶{self.paragraph + 1}"
        elif self.kind in {LocatorKind.WORD_TABLE, LocatorKind.HTML_TABLE} and (
            self.table is not None
        ):
            return f"Table {self.table + 1}"
        elif self.kind == LocatorKind.EPUB_SECTION:
            if self.page is not None and self.paragraph is not None:
                return f"Ch.{self.page} ¶{self.paragraph + 1}"
            if self.page is not None:
                return f"Ch.{self.page}"
            if self.paragraph is not None:
                return f"¶{self.paragraph + 1}"
        elif self.kind == LocatorKind.EPUB_TABLE:
            if self.page is not None and self.table is not None:
                return f"Ch.{self.page} Table {self.table + 1}"
            if self.page is not None:
                return f"Ch.{self.page}"
            if self.table is not None:
                return f"Table {self.table + 1}"
        elif self.kind == LocatorKind.HELP_TOPIC:
            if self.page is not None and self.paragraph is not None:
                return f"Topic {self.page} ¶{self.paragraph + 1}"
            if self.page is not None:
                return f"Topic {self.page}"
            if self.paragraph is not None:
                return f"¶{self.paragraph + 1}"
        elif self.kind == LocatorKind.HELP_TABLE:
            if self.page is not None and self.table is not None:
                return f"Topic {self.page} Table {self.table + 1}"
            if self.page is not None:
                return f"Topic {self.page}"
            if self.table is not None:
                return f"Table {self.table + 1}"
        return self.kind.value

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"kind": self.kind.value}
        for key in (
            "start_line",
            "end_line",
            "page",
            "sheet",
            "cell_range",
            "paragraph",
            "table",
            "heading",
            "char_start",
            "char_end",
        ):
            value = getattr(self, key)
            if value is not None:
                data[key] = value
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Locator:
        raw_kind = data.get("kind")
        if not isinstance(raw_kind, str | LocatorKind):
            raise ValueError("kind must be a string")
        return cls(
            kind=raw_kind if isinstance(raw_kind, LocatorKind) else LocatorKind(raw_kind),
            start_line=_opt_int(data.get("start_line")),
            end_line=_opt_int(data.get("end_line")),
            page=_opt_int(data.get("page")),
            sheet=_opt_str(data.get("sheet"), "sheet"),
            cell_range=_opt_str(data.get("cell_range"), "cell_range"),
            paragraph=_opt_int(data.get("paragraph")),
            table=_opt_int(data.get("table")),
            heading=_opt_str(data.get("heading"), "heading"),
            char_start=_opt_int(data.get("char_start")),
            char_end=_opt_int(data.get("char_end")),
        )


@dataclass(frozen=True, slots=True)
class TableRow:
    """One non-empty source row with its true 1-based row number."""

    row_number: int
    cells: tuple[str, ...]

    def __post_init__(self) -> None:
        _check_int(self.row_number, "row_number", minimum=1)
        for cell in self.cells:
            if "\n" in cell or "\r" in cell:
                raise ValueError("table row cells must not contain newline characters")

    @property
    def text(self) -> str:
        return "\t".join(self.cells).rstrip()

    def to_dict(self) -> dict[str, object]:
        return {"row_number": self.row_number, "cells": list(self.cells)}

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> TableRow:
        raw_cells = data.get("cells")
        if not isinstance(raw_cells, list | tuple):
            raise ValueError("cells must be a sequence")
        if any(not isinstance(item, str) for item in raw_cells):
            raise ValueError("cells items must be strings")
        return cls(
            row_number=_req_int(data.get("row_number"), "row_number"),
            cells=tuple(str(item) for item in raw_cells),
        )


@dataclass(frozen=True, slots=True)
class ParsedBlock:
    """A single structural unit emitted by a format parser."""

    text: str
    locator: Locator
    heading: str | None = None
    rows: tuple[TableRow, ...] | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "text": self.text,
            "locator": self.locator.to_dict(),
        }
        if self.heading is not None:
            data["heading"] = self.heading
        if self.rows is not None:
            data["rows"] = [row.to_dict() for row in self.rows]
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ParsedBlock:
        raw_rows = data.get("rows")
        if raw_rows is None:
            rows = None
        elif isinstance(raw_rows, list | tuple):
            rows = tuple(TableRow.from_dict(_req_mapping(item, "row")) for item in raw_rows)
        else:
            raise ValueError("rows must be a sequence or None")
        return cls(
            text=_req_str(data, "text"),
            locator=Locator.from_dict(_req_mapping(data.get("locator"), "locator")),
            heading=_opt_str(data.get("heading"), "heading"),
            rows=rows,
        )


@dataclass(slots=True)
class ParsedDocument:
    """Structured output of parsing a single file or stream."""

    blocks: list[ParsedBlock] = field(default_factory=list)
    source_name: str = ""
    format: str = ""
    diagnostics: list[str] = field(default_factory=list)
    needs_ocr: bool = False
    empty_pages: list[int] = field(default_factory=list)
    reading_text: str = ""
    reading_format: str = ""

    def __post_init__(self) -> None:
        for page in self.empty_pages:
            _check_int(page, "empty_pages[]", minimum=1)

    def to_dict(self) -> dict[str, object]:
        return {
            "blocks": [block.to_dict() for block in self.blocks],
            "source_name": self.source_name,
            "format": self.format,
            "diagnostics": list(self.diagnostics),
            "needs_ocr": self.needs_ocr,
            "empty_pages": list(self.empty_pages),
            "reading_text": self.reading_text,
            "reading_format": self.reading_format,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ParsedDocument:
        raw_blocks = data.get("blocks", [])
        raw_diag = data.get("diagnostics", [])
        raw_empty = data.get("empty_pages", [])
        if not isinstance(raw_blocks, list | tuple):
            raise ValueError("blocks must be a sequence")
        if not isinstance(raw_diag, list | tuple):
            raise ValueError("diagnostics must be a sequence")
        if not isinstance(raw_empty, list | tuple):
            raise ValueError("empty_pages must be a sequence")
        if any(not isinstance(item, str) for item in raw_diag):
            raise ValueError("diagnostics items must be strings")
        raw_needs_ocr = data.get("needs_ocr", False)
        if not isinstance(raw_needs_ocr, bool):
            raise ValueError("needs_ocr must be a boolean")
        return cls(
            blocks=[ParsedBlock.from_dict(_req_mapping(item, "block")) for item in raw_blocks],
            source_name=_opt_default_str(data, "source_name"),
            format=_opt_default_str(data, "format"),
            diagnostics=list(raw_diag),
            needs_ocr=raw_needs_ocr,
            empty_pages=[_req_int(item, "empty_pages[]", minimum=1) for item in raw_empty],
            reading_text=_opt_default_str(data, "reading_text"),
            reading_format=_opt_default_str(data, "reading_format"),
        )


@dataclass(frozen=True, slots=True)
class ChunkOptions:
    """Deterministic structure-aware chunking parameters."""

    target_tokens: int = 400
    overlap_tokens: int = 60
    min_word_ratio: float = 0.2
    table_mode: Literal["row", "budget"] = "row"

    def __post_init__(self) -> None:
        _check_int(self.target_tokens, "target_tokens", minimum=1)
        _check_int(self.overlap_tokens, "overlap_tokens", minimum=0)
        if self.overlap_tokens >= self.target_tokens:
            raise ValueError("overlap_tokens must be smaller than target_tokens")
        if (
            isinstance(self.min_word_ratio, bool)
            or not isinstance(self.min_word_ratio, int | float)
            or not 0.0 <= self.min_word_ratio <= 1.0
        ):
            raise ValueError("min_word_ratio must be between 0.0 and 1.0")
        if self.table_mode not in {"row", "budget"}:
            raise ValueError("table_mode must be 'row' or 'budget'")


@dataclass(frozen=True, slots=True)
class Chunk:
    """An immutable text chunk traceable back to an exact source locator."""

    chunk_id: str
    ordinal: int
    text: str
    content_hash: str
    locator: Locator
    block_index: int
    document_id: str | None = None

    def __post_init__(self) -> None:
        _check_int(self.ordinal, "ordinal", minimum=0)
        _check_int(self.block_index, "block_index", minimum=0)

    def search_text(self, *, include_heading: bool = True) -> str:
        """Return search/embedding text optionally enriched with section heading.

        Never mutates the verbatim ``text`` attribute stored for citations.
        """
        heading = self.locator.heading
        if not include_heading or not heading:
            return self.text
        first_line = self.text.split("\n", 1)[0].strip()
        match = ATX_HEADING_RE.fullmatch(first_line)
        if first_line == heading or (match and match.group(1).strip() == heading):
            return self.text
        return f"{heading[:MAX_HEADING_CHARS]}\n{self.text}"

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "chunk_id": self.chunk_id,
            "ordinal": self.ordinal,
            "text": self.text,
            "content_hash": self.content_hash,
            "locator": self.locator.to_dict(),
            "block_index": self.block_index,
        }
        if self.document_id is not None:
            data["document_id"] = self.document_id
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Chunk:
        return cls(
            chunk_id=_req_str(data, "chunk_id"),
            ordinal=_req_int(data.get("ordinal"), "ordinal"),
            text=_req_str(data, "text"),
            content_hash=_req_str(data, "content_hash"),
            locator=Locator.from_dict(_req_mapping(data.get("locator"), "locator")),
            block_index=_req_int(data.get("block_index"), "block_index"),
            document_id=_opt_str(data.get("document_id"), "document_id"),
        )


_STRICT_INT_RE = re.compile(r"^[-+]?[0-9]+$")


def _check_int(value: object, field_name: str, *, minimum: int | None = None) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}")


def _req_mapping(value: object, field_name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{field_name} must be a mapping")
    return value


def _req_int(value: object, field_name: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and _STRICT_INT_RE.fullmatch(value):
        parsed = int(value)
    else:
        raise ValueError(f"{field_name} must be an integer")
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}")
    return parsed


def _opt_int(value: object) -> int | None:
    if value is None:
        return None
    return _req_int(value, "integer field")


def _req_str(data: Mapping[str, object], field_name: str) -> str:
    value = data.get(field_name)
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    return value


def _opt_default_str(data: Mapping[str, object], field_name: str) -> str:
    if field_name not in data:
        return ""
    value = data[field_name]
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    return value


def _opt_str(value: object, field_name: str = "string field") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None")
    return value


__all__ = [
    "ATX_HEADING_RE",
    "Chunk",
    "ChunkOptions",
    "Locator",
    "LocatorKind",
    "MAX_HEADING_CHARS",
    "ParsedBlock",
    "ParsedDocument",
    "TABLE_LOCATOR_KINDS",
    "TableRow",
]
