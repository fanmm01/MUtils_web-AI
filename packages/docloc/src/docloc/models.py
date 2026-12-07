"""Zero-dependency core data models for located documents and chunks."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

_ATX_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_MAX_HEADING_CHARS = 256


class LocatorKind(StrEnum):
    """Coordinate system used to trace a block or chunk back to its source."""

    MARKDOWN_LINES = "markdown_lines"
    TEXT_LINES = "text_lines"
    WORD_PARAGRAPH = "word_paragraph"
    WORD_TABLE = "word_table"
    EXCEL_RANGE = "excel_range"
    PDF_PAGE = "pdf_page"
    SLIDE_PAGE = "slide_page"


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
        if self.start_line is not None and self.start_line < 1:
            raise ValueError("start_line must be >= 1")
        if self.end_line is not None and self.end_line < 1:
            raise ValueError("end_line must be >= 1")
        if (
            self.start_line is not None
            and self.end_line is not None
            and self.end_line < self.start_line
        ):
            raise ValueError("end_line must be >= start_line")
        if self.page is not None and self.page < 1:
            raise ValueError("page must be >= 1")
        if self.paragraph is not None and self.paragraph < 0:
            raise ValueError("paragraph must be >= 0")
        if self.table is not None and self.table < 0:
            raise ValueError("table must be >= 0")
        if self.char_start is not None and self.char_start < 0:
            raise ValueError("char_start must be >= 0")
        if self.char_end is not None and self.char_end < 0:
            raise ValueError("char_end must be >= 0")
        if (
            self.char_start is not None
            and self.char_end is not None
            and self.char_end < self.char_start
        ):
            raise ValueError("char_end must be >= char_start")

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
        elif self.kind == LocatorKind.EXCEL_RANGE:
            if self.sheet and self.cell_range:
                return f"{self.sheet}!{self.cell_range}"
            if self.sheet:
                return self.sheet
            if self.cell_range:
                return self.cell_range
        elif self.kind == LocatorKind.WORD_PARAGRAPH and self.paragraph is not None:
            return f"¶{self.paragraph + 1}"
        elif self.kind == LocatorKind.WORD_TABLE and self.table is not None:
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
        return cls(
            kind=LocatorKind(str(data["kind"])),
            start_line=_opt_int(data.get("start_line")),
            end_line=_opt_int(data.get("end_line")),
            page=_opt_int(data.get("page")),
            sheet=_opt_str(data.get("sheet")),
            cell_range=_opt_str(data.get("cell_range")),
            paragraph=_opt_int(data.get("paragraph")),
            table=_opt_int(data.get("table")),
            heading=_opt_str(data.get("heading")),
            char_start=_opt_int(data.get("char_start")),
            char_end=_opt_int(data.get("char_end")),
        )


@dataclass(frozen=True, slots=True)
class TableRow:
    """One non-empty source row with its true 1-based row number."""

    row_number: int
    cells: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.row_number < 1:
            raise ValueError("row_number must be >= 1")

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
        rows = (
            tuple(TableRow.from_dict(_req_mapping(item, "row")) for item in raw_rows)
            if isinstance(raw_rows, list | tuple)
            else None
        )
        return cls(
            text=str(data["text"]),
            locator=Locator.from_dict(_req_mapping(data.get("locator"), "locator")),
            heading=_opt_str(data.get("heading")),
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
        return cls(
            blocks=[
                ParsedBlock.from_dict(_req_mapping(item, "block"))
                for item in (raw_blocks if isinstance(raw_blocks, list | tuple) else [])
            ],
            source_name=str(data.get("source_name", "")),
            format=str(data.get("format", "")),
            diagnostics=[
                str(item) for item in (raw_diag if isinstance(raw_diag, list | tuple) else [])
            ],
            needs_ocr=bool(data.get("needs_ocr", False)),
            empty_pages=[
                _req_int(item, "empty_pages[]")
                for item in (raw_empty if isinstance(raw_empty, list | tuple) else [])
            ],
            reading_text=str(data.get("reading_text", "")),
            reading_format=str(data.get("reading_format", "")),
        )


@dataclass(frozen=True, slots=True)
class ChunkOptions:
    """Deterministic structure-aware chunking parameters."""

    target_tokens: int = 400
    overlap_tokens: int = 60
    min_word_ratio: float = 0.2
    table_mode: Literal["row", "budget"] = "row"

    def __post_init__(self) -> None:
        if self.target_tokens < 1:
            raise ValueError("target_tokens must be >= 1")
        if self.overlap_tokens < 0:
            raise ValueError("overlap_tokens must be >= 0")
        if self.overlap_tokens >= self.target_tokens:
            raise ValueError("overlap_tokens must be smaller than target_tokens")
        if not 0.0 <= self.min_word_ratio <= 1.0:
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
        if self.ordinal < 0:
            raise ValueError("ordinal must be >= 0")
        if self.block_index < 0:
            raise ValueError("block_index must be >= 0")

    def search_text(self, *, include_heading: bool = True) -> str:
        """Return search/embedding text optionally enriched with section heading.

        Never mutates the verbatim ``text`` attribute stored for citations.
        """
        heading = self.locator.heading
        if not include_heading or not heading:
            return self.text
        first_line = self.text.split("\n", 1)[0].strip()
        match = _ATX_HEADING.fullmatch(first_line)
        if first_line == heading or (match and match.group(1).strip() == heading):
            return self.text
        return f"{heading[:_MAX_HEADING_CHARS]}\n{self.text}"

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
            chunk_id=str(data["chunk_id"]),
            ordinal=_req_int(data.get("ordinal"), "ordinal"),
            text=str(data["text"]),
            content_hash=str(data["content_hash"]),
            locator=Locator.from_dict(_req_mapping(data.get("locator"), "locator")),
            block_index=_req_int(data.get("block_index"), "block_index"),
            document_id=_opt_str(data.get("document_id")),
        )


def _req_mapping(value: object, field_name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{field_name} must be a mapping")
    return value


def _req_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise ValueError(f"{field_name} must be an integer")
    return int(value)


def _opt_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise ValueError("expected an integer or None")
    return int(value)


def _opt_str(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


__all__ = [
    "Chunk",
    "ChunkOptions",
    "Locator",
    "LocatorKind",
    "ParsedBlock",
    "ParsedDocument",
    "TableRow",
]
