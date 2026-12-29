"""Deterministic reading projections and bounded chunk preview context windows."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from docloc.models import TABLE_LOCATOR_KINDS, Chunk, LocatorKind, ParsedDocument
from docloc.parsers.xlsx import col_letter

ProjectionStatus = Literal["mapped", "ambiguous", "unavailable"]
_CELL_RANGE_PART_RE = re.compile(r"^([A-Z]+)([1-9]\d*):([A-Z]+)([1-9]\d*)$")
_LINE_KINDS = frozenset({LocatorKind.TEXT_LINES, LocatorKind.MARKDOWN_LINES})


@dataclass(frozen=True, slots=True)
class ProjectionMatch:
    """Result of locating a chunk within a document's reading projection."""

    ranges: tuple[tuple[int, int], ...] = ()
    status: ProjectionStatus = "unavailable"
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "status": self.status,
            "ranges": [list(item) for item in self.ranges],
        }
        if self.reason:
            data["reason"] = self.reason
        return data


@dataclass(frozen=True, slots=True)
class ContextLine:
    """One 1-based line inside a bounded reading context window."""

    line: int
    text: str
    cited: bool

    def to_dict(self) -> dict[str, object]:
        return {"line": self.line, "text": self.text, "cited": self.cited}


@dataclass(frozen=True, slots=True)
class ContextWindow:
    """One contiguous slice of reading lines around one or more cited ranges."""

    start_line: int
    end_line: int
    cited_ranges: tuple[tuple[int, int], ...]
    lines: tuple[ContextLine, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "start_line": self.start_line,
            "end_line": self.end_line,
            "cited_ranges": [list(item) for item in self.cited_ranges],
            "lines": [line.to_dict() for line in self.lines],
        }


@dataclass(frozen=True, slots=True)
class ReadingContext:
    """Bounded preview context for a chunk inside a reading projection."""

    status: ProjectionStatus
    reading_format: str
    basis: str
    total_lines: int
    quoted: str = ""
    cited_ranges: tuple[tuple[int, int], ...] = ()
    windows: tuple[ContextWindow, ...] = ()
    truncated: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "status": self.status,
            "reading_format": self.reading_format,
            "basis": self.basis,
            "total_lines": self.total_lines,
            "quoted": self.quoted,
            "cited_ranges": [list(item) for item in self.cited_ranges],
            "windows": [window.to_dict() for window in self.windows],
            "truncated": self.truncated,
        }
        if self.reason:
            data["reason"] = self.reason
        return data


@dataclass(frozen=True, slots=True)
class ReadingProjection:
    """Line-indexed display projection of a parsed document."""

    text: str
    reading_format: str
    lines: tuple[str, ...]
    basis: str
    block_spans: tuple[tuple[int, int, int], ...] = ()
    block_kinds: tuple[tuple[int, LocatorKind], ...] = ()
    block_sheets: tuple[tuple[int, str], ...] = ()
    block_pages: tuple[tuple[int, int], ...] = ()
    block_tables: tuple[tuple[int, int], ...] = ()
    block_paragraphs: tuple[tuple[int, int], ...] = ()
    block_headings: tuple[tuple[int, str], ...] = ()
    block_row_numbers: tuple[tuple[int, tuple[int, ...]], ...] = ()
    block_column_widths: tuple[tuple[int, int], ...] = ()
    block_cell_ranges: tuple[tuple[int, str], ...] = ()
    block_source_lines: tuple[tuple[int, int, int], ...] = ()

    @property
    def total_lines(self) -> int:
        return len(self.lines)


def normalize_text(text: str) -> str:
    """Normalize line endings to ``\\n`` without altering content."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def build_reading_projection(document: ParsedDocument) -> ReadingProjection:
    """Build a deterministic line-indexed projection from a :class:`ParsedDocument`."""
    if document.reading_text.strip():
        normalized = normalize_text(document.reading_text)
        fmt = document.reading_format or ("markdown" if document.format == "md" else "text")
        rt_spans: list[tuple[int, int, int]] = []
        rt_kinds: list[tuple[int, LocatorKind]] = []
        rt_headings: list[tuple[int, str]] = []
        for block_index, block in enumerate(document.blocks):
            if block.locator.start_line is not None and block.locator.end_line is not None:
                rt_spans.append(
                    (block_index, block.locator.start_line, block.locator.end_line)
                )
            rt_kinds.append((block_index, block.locator.kind))
            if block.locator.heading is not None:
                rt_headings.append((block_index, block.locator.heading))
        return ReadingProjection(
            text=normalized,
            reading_format=fmt,
            lines=tuple(normalized.split("\n")) if normalized else (),
            basis="parser-reading-text",
            block_spans=tuple(rt_spans),
            block_kinds=tuple(rt_kinds),
            block_headings=tuple(rt_headings),
        )

    parts: list[str] = []
    block_spans: list[tuple[int, int, int]] = []
    block_kinds: list[tuple[int, LocatorKind]] = []
    block_sheets: list[tuple[int, str]] = []
    block_pages: list[tuple[int, int]] = []
    block_tables: list[tuple[int, int]] = []
    block_paragraphs: list[tuple[int, int]] = []
    block_headings: list[tuple[int, str]] = []
    block_row_numbers: list[tuple[int, tuple[int, ...]]] = []
    block_column_widths: list[tuple[int, int]] = []
    block_cell_ranges: list[tuple[int, str]] = []
    block_source_lines: list[tuple[int, int, int]] = []
    current_line = 1
    for block_index, block in enumerate(document.blocks):
        if not block.text.strip():
            continue
        normalized_block = normalize_text(block.text)
        line_count = normalized_block.count("\n") + 1
        start_line = current_line
        end_line = current_line + line_count - 1
        block_spans.append((block_index, start_line, end_line))
        block_kinds.append((block_index, block.locator.kind))
        if (
            block.locator.kind in _LINE_KINDS
            and block.locator.start_line is not None
            and block.locator.end_line is not None
        ):
            block_source_lines.append(
                (block_index, block.locator.start_line, block.locator.end_line)
            )
        if block.locator.sheet is not None:
            block_sheets.append((block_index, block.locator.sheet))
        if block.locator.page is not None:
            block_pages.append((block_index, block.locator.page))
        if block.locator.table is not None:
            block_tables.append((block_index, block.locator.table))
        if block.locator.paragraph is not None:
            block_paragraphs.append((block_index, block.locator.paragraph))
        if block.locator.heading is not None:
            block_headings.append((block_index, block.locator.heading))
        if block.locator.cell_range is not None:
            block_cell_ranges.append((block_index, block.locator.cell_range))
        if block.rows and len(block.rows) == line_count:
            block_row_numbers.append(
                (block_index, tuple(row.row_number for row in block.rows))
            )
            width = max(1, max(len(row.cells) for row in block.rows))
            block_column_widths.append((block_index, width))
        parts.append(normalized_block)
        current_line = end_line + 2

    joined = "\n\n".join(parts)
    fmt = document.reading_format or ("markdown" if document.format == "md" else "text")
    return ReadingProjection(
        text=joined,
        reading_format=fmt,
        lines=tuple(joined.split("\n")) if joined else (),
        basis="joined-blocks",
        block_spans=tuple(block_spans),
        block_kinds=tuple(block_kinds),
        block_sheets=tuple(block_sheets),
        block_pages=tuple(block_pages),
        block_tables=tuple(block_tables),
        block_paragraphs=tuple(block_paragraphs),
        block_headings=tuple(block_headings),
        block_row_numbers=tuple(block_row_numbers),
        block_column_widths=tuple(block_column_widths),
        block_cell_ranges=tuple(block_cell_ranges),
        block_source_lines=tuple(block_source_lines),
    )


def _shift_ranges(
    ranges: tuple[tuple[int, int], ...],
    offset: int,
) -> tuple[tuple[int, int], ...]:
    if offset == 0:
        return ranges
    return tuple((start + offset, end + offset) for start, end in ranges)


def _validate_reading_text_range(
    chunk: Chunk,
    projection: ReadingProjection,
    start_line: int,
    end_line: int,
) -> str | None:
    c_start = chunk.locator.char_start
    c_end = chunk.locator.char_end
    if (c_start is None) != (c_end is None):
        return "chunk has incomplete character offsets"

    if projection.block_spans:
        covering_idx: int | None = None
        covering_span: tuple[int, int] | None = None
        for b_idx, b_start, b_end in projection.block_spans:
            if b_start <= start_line and end_line <= b_end:
                covering_idx = b_idx
                covering_span = (b_start, b_end)
                break
        if covering_idx is None or covering_span is None:
            if c_start is not None or c_end is not None:
                return "chunk character offsets cannot be verified across source blocks"
            if projection.block_kinds:
                kind_map = dict(projection.block_kinds)
                overlapping_kinds = {
                    kind_map[b_idx]
                    for b_idx, b_start, b_end in projection.block_spans
                    if b_start <= end_line and start_line <= b_end and b_idx in kind_map
                }
                if overlapping_kinds:
                    if overlapping_kinds != {chunk.locator.kind}:
                        return "chunk locator kind does not match its source blocks"
                elif chunk.locator.kind not in kind_map.values():
                    return "chunk locator kind does not match its source blocks"
            if chunk.locator.heading is not None:
                return "chunk heading does not match its source block"
            return None
        if projection.block_kinds:
            kind_map = dict(projection.block_kinds)
            if kind_map.get(covering_idx) != chunk.locator.kind:
                return "chunk locator kind does not match its source block"
        if chunk.locator.heading is not None or (c_start is not None and c_end is not None):
            heading_map = dict(projection.block_headings)
            if heading_map.get(covering_idx) != chunk.locator.heading:
                return "chunk heading does not match its source block"
        if c_start is not None and c_end is not None:
            b_start, b_end = covering_span
            block_text = "\n".join(projection.lines[b_start - 1 : b_end])
            raw_chunk_text = normalize_text(chunk.text)
            if c_end > len(block_text) or block_text[c_start:c_end] != raw_chunk_text:
                return "chunk text does not match source block character offsets"
            leading_nl = len(raw_chunk_text) - len(raw_chunk_text.lstrip("\n"))
            trailing_nl = len(raw_chunk_text) - len(raw_chunk_text.rstrip("\n"))
            eff_start = c_start + leading_nl
            eff_end = c_end - trailing_nl
            exp_start = b_start + block_text.count("\n", 0, eff_start)
            exp_end = b_start + block_text.count("\n", 0, eff_end)
            if (start_line, end_line) != (exp_start, exp_end):
                return "chunk line numbers do not match character offsets"
    else:
        if c_start is not None or c_end is not None:
            return "chunk character offsets cannot be verified without block metadata"
        if projection.block_kinds and chunk.locator.kind not in {
            kind for _, kind in projection.block_kinds
        }:
            return "chunk locator kind does not match its source blocks"
        if chunk.locator.heading is not None:
            return "chunk heading cannot be verified without block metadata"
    return None


def locate_chunk_in_projection(chunk: Chunk, projection: ReadingProjection) -> ProjectionMatch:
    """Locate a chunk in ``projection`` using proof-based matching (never guessing)."""
    text = normalize_text(chunk.text).strip("\n")
    if not text.strip():
        return ProjectionMatch(status="unavailable", reason="chunk text is empty")

    lines = projection.lines
    if not lines:
        return ProjectionMatch(status="unavailable", reason="reading projection is empty")

    start = chunk.locator.start_line
    if projection.basis == "parser-reading-text":
        if chunk.locator.kind not in {LocatorKind.TEXT_LINES, LocatorKind.MARKDOWN_LINES}:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk locator kind does not match line-based reading projection",
            )
        if (
            chunk.locator.page is not None
            or chunk.locator.sheet is not None
            or chunk.locator.table is not None
            or chunk.locator.paragraph is not None
            or chunk.locator.cell_range is not None
        ):
            return ProjectionMatch(
                status="unavailable",
                reason="chunk locator contains fields invalid for line-based reading projection",
            )
        if start is not None:
            end = start + text.count("\n")
            if (
                end <= len(lines)
                and chunk.locator.end_line in {None, end}
                and _find_inline_matches(lines[start - 1 : end], text)
            ):
                err = _validate_reading_text_range(chunk, projection, start, end)
                if err is not None:
                    return ProjectionMatch(status="unavailable", reason=err)
                return ProjectionMatch(ranges=((start, end),), status="mapped")
            return ProjectionMatch(
                status="unavailable", reason="chunk text does not match its source lines"
            )

    search_lines = lines
    line_offset = 0
    if projection.basis == "joined-blocks" and projection.block_spans:
        span_map = {
            block_index: (span_start, span_end)
            for block_index, span_start, span_end in projection.block_spans
        }
        span = span_map.get(chunk.block_index)
        if span is None:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk block_index is not present in reading projection",
            )
        if projection.block_kinds:
            kind_map = dict(projection.block_kinds)
            if kind_map.get(chunk.block_index) != chunk.locator.kind:
                return ProjectionMatch(
                    status="unavailable",
                    reason="chunk locator kind does not match its source block",
                )
        sheet_map = dict(projection.block_sheets)
        if sheet_map.get(chunk.block_index) != chunk.locator.sheet:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk sheet does not match its source block",
            )
        page_map = dict(projection.block_pages)
        if page_map.get(chunk.block_index) != chunk.locator.page:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk page does not match its source block",
            )
        table_map = dict(projection.block_tables)
        if table_map.get(chunk.block_index) != chunk.locator.table:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk table does not match its source block",
            )
        paragraph_map = dict(projection.block_paragraphs)
        if paragraph_map.get(chunk.block_index) != chunk.locator.paragraph:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk paragraph does not match its source block",
            )
        heading_map = dict(projection.block_headings)
        if heading_map.get(chunk.block_index) != chunk.locator.heading:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk heading does not match its source block",
            )
        if chunk.locator.kind not in _LINE_KINDS and (
            chunk.locator.start_line is not None or chunk.locator.end_line is not None
        ):
            return ProjectionMatch(
                status="unavailable",
                reason="chunk locator contains line numbers invalid for non-line block",
            )
        if chunk.locator.kind not in TABLE_LOCATOR_KINDS and chunk.locator.cell_range is not None:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk locator contains cell_range invalid for non-table block",
            )
        span_start, span_end = span
        search_lines = lines[span_start - 1 : span_end]
        line_offset = span_start - 1

    if chunk.locator.kind in TABLE_LOCATOR_KINDS:
        if chunk.locator.char_start is not None or chunk.locator.char_end is not None:
            return ProjectionMatch(
                status="unavailable",
                reason="table chunk must not specify character offsets",
            )
        has_spans = projection.basis == "joined-blocks" and bool(projection.block_spans)
        row_nums_map = dict(projection.block_row_numbers)
        col_widths_map = dict(projection.block_column_widths)
        cell_ranges_map = dict(projection.block_cell_ranges)
        block_rows = row_nums_map.get(chunk.block_index) if has_spans else None
        block_cell_range = cell_ranges_map.get(chunk.block_index) if has_spans else None
        if chunk.locator.kind == LocatorKind.EXCEL_RANGE and block_rows is not None:
            if chunk.locator.cell_range is None:
                if block_cell_range is not None:
                    return ProjectionMatch(
                        status="unavailable",
                        reason="spreadsheet table chunk is missing required cell_range",
                    )
            else:
                width = col_widths_map.get(chunk.block_index)
                if width is None:
                    width = max(1, max(line.count("\t") + 1 for line in search_lines))
                exact_excel = _locate_excel_rows_by_range(
                    text,
                    search_lines,
                    chunk.locator.cell_range,
                    block_rows,
                    expected_last_col=col_letter(width - 1),
                )
                return ProjectionMatch(
                    ranges=_shift_ranges(exact_excel.ranges, line_offset),
                    status=exact_excel.status,
                    reason=exact_excel.reason,
                )
        elif has_spans and chunk.locator.cell_range != block_cell_range:
            return ProjectionMatch(
                status="unavailable",
                reason="table chunk cell_range does not match its source block",
            )
        exact_table = _locate_table_rows(text, search_lines)
        return ProjectionMatch(
            ranges=_shift_ranges(exact_table.ranges, line_offset),
            status=exact_table.status,
            reason=exact_table.reason,
        )

    has_joined_span = projection.basis == "joined-blocks" and bool(projection.block_spans)
    joined_source_lines: tuple[int, int] | None = None
    if has_joined_span and chunk.locator.kind in _LINE_KINDS:
        source_line_map = {
            b_idx: (s_line, e_line) for b_idx, s_line, e_line in projection.block_source_lines
        }
        joined_source_lines = source_line_map.get(chunk.block_index)
        if joined_source_lines is None:
            if chunk.locator.start_line is not None or chunk.locator.end_line is not None:
                return ProjectionMatch(
                    status="unavailable",
                    reason="chunk line numbers cannot be verified against source block",
                )
        else:
            src_start, src_end = joined_source_lines
            if chunk.locator.start_line is not None and not (
                src_start <= chunk.locator.start_line <= src_end
            ):
                return ProjectionMatch(
                    status="unavailable",
                    reason="chunk start_line is outside its source block",
                )
            if chunk.locator.end_line is not None and not (
                src_start <= chunk.locator.end_line <= src_end
            ):
                return ProjectionMatch(
                    status="unavailable",
                    reason="chunk end_line is outside its source block",
                )

    def _check_joined_line_bounds(rel_start: int, rel_end: int) -> str | None:
        if joined_source_lines is None:
            return None
        src_start, _ = joined_source_lines
        exp_start = src_start + rel_start - 1
        exp_end = src_start + rel_end - 1
        if chunk.locator.start_line is not None and chunk.locator.start_line != exp_start:
            return "chunk text does not match its source lines"
        if chunk.locator.end_line is not None and chunk.locator.end_line != exp_end:
            return "chunk text does not match its source lines"
        return None

    if has_joined_span and (
        chunk.locator.char_start is not None or chunk.locator.char_end is not None
    ):
        c_start = chunk.locator.char_start
        c_end = chunk.locator.char_end
        if c_start is None or c_end is None:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk has incomplete character offsets",
            )
        block_text = "\n".join(search_lines)
        raw_chunk_text = normalize_text(chunk.text)
        if c_end > len(block_text) or block_text[c_start:c_end] != raw_chunk_text:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk text does not match source block character offsets",
            )
        leading_nl = len(raw_chunk_text) - len(raw_chunk_text.lstrip("\n"))
        trailing_nl = len(raw_chunk_text) - len(raw_chunk_text.rstrip("\n"))
        eff_start = c_start + leading_nl
        eff_end = c_end - trailing_nl
        rel_start = 1 + block_text.count("\n", 0, eff_start)
        rel_end = 1 + block_text.count("\n", 0, eff_end)
        line_err = _check_joined_line_bounds(rel_start, rel_end)
        if line_err is not None:
            return ProjectionMatch(status="unavailable", reason=line_err)
        return ProjectionMatch(
            ranges=_shift_ranges(((rel_start, rel_end),), line_offset),
            status="mapped",
        )

    matches = _find_inline_matches(search_lines, text)
    if len(matches) == 1:
        if projection.basis == "parser-reading-text":
            if chunk.locator.end_line is not None and matches[0][1] != chunk.locator.end_line:
                return ProjectionMatch(
                    status="unavailable",
                    reason="chunk text does not match its source lines",
                )
            err = _validate_reading_text_range(chunk, projection, matches[0][0], matches[0][1])
            if err is not None:
                return ProjectionMatch(status="unavailable", reason=err)
        else:
            line_err = _check_joined_line_bounds(matches[0][0], matches[0][1])
            if line_err is not None:
                return ProjectionMatch(status="unavailable", reason=line_err)
        return ProjectionMatch(
            ranges=_shift_ranges((matches[0],), line_offset),
            status="mapped",
        )
    if matches:
        if projection.basis == "parser-reading-text":
            last_err: str | None = None
            any_valid = False
            for m_start, m_end in matches:
                if chunk.locator.end_line is not None and m_end != chunk.locator.end_line:
                    last_err = "chunk text does not match its source lines"
                    continue
                err = _validate_reading_text_range(chunk, projection, m_start, m_end)
                if err is None:
                    any_valid = True
                else:
                    last_err = err
            if not any_valid and last_err is not None:
                return ProjectionMatch(status="unavailable", reason=last_err)
        return ProjectionMatch(
            status="ambiguous",
            reason="chunk text appears multiple times in the projection",
        )

    pieces = _locate_pieces(text, search_lines)
    if pieces is not None:
        if projection.basis == "parser-reading-text":
            if chunk.locator.end_line is not None:
                return ProjectionMatch(
                    status="unavailable",
                    reason="chunk end_line cannot be verified for multi-passage match",
                )
            if chunk.locator.char_start is not None or chunk.locator.char_end is not None:
                return ProjectionMatch(
                    status="unavailable",
                    reason="chunk character offsets cannot be verified for multi-passage match",
                )
            if chunk.locator.heading is not None:
                return ProjectionMatch(
                    status="unavailable",
                    reason="chunk heading cannot be verified for multi-passage match",
                )
            if projection.block_kinds:
                kind_map = dict(projection.block_kinds)
                overlapping_kinds = {
                    kind_map[b_idx]
                    for p_start, p_end in pieces
                    for b_idx, b_start, b_end in projection.block_spans
                    if b_start <= p_end and p_start <= b_end and b_idx in kind_map
                }
                if overlapping_kinds:
                    if overlapping_kinds != {chunk.locator.kind}:
                        return ProjectionMatch(
                            status="unavailable",
                            reason="chunk locator kind does not match its source blocks",
                        )
                elif chunk.locator.kind not in kind_map.values():
                    return ProjectionMatch(
                        status="unavailable",
                        reason="chunk locator kind does not match its source blocks",
                    )
        return ProjectionMatch(
            ranges=_shift_ranges(pieces, line_offset),
            status="mapped",
            reason="chunk composed of multiple distinct passages",
        )

    return ProjectionMatch(
        status="unavailable",
        reason="chunk text could not be located in the reading projection",
    )


def _find_matches(lines: tuple[str, ...], needle: list[str]) -> list[tuple[int, int]]:
    wanted = [line.rstrip() for line in needle]
    width = len(wanted)
    if width == 0 or width > len(lines):
        return []
    found: list[tuple[int, int]] = []
    for start in range(0, len(lines) - width + 1):
        if all(lines[start + offset].rstrip() == wanted[offset] for offset in range(width)):
            found.append((start + 1, start + width))
    return found


def _find_inline_matches(lines: tuple[str, ...], text: str) -> list[tuple[int, int]]:
    if not text.strip():
        return []
    wanted = [line.rstrip() for line in text.split("\n")]
    width = len(wanted)
    matches: list[tuple[int, int]] = []
    for index, line in enumerate(lines):
        if index + width > len(lines):
            break
        if width == 1:
            if wanted[0] in line:
                matches.append((index + 1, index + 1))
        else:
            first = wanted[0]
            last = wanted[-1]
            first_ok = line.rstrip().endswith(first) if first else line.rstrip() == ""
            last_line = lines[index + width - 1]
            last_ok = last_line.startswith(last) if last else last_line.rstrip() == ""
            if (
                first_ok
                and last_ok
                and [item.rstrip() for item in lines[index + 1 : index + width - 1]]
                == wanted[1:-1]
            ):
                matches.append((index + 1, index + width))
    return matches


def _merge_line_numbers(numbers: list[int]) -> tuple[tuple[int, int], ...]:
    merged: list[tuple[int, int]] = []
    for num in numbers:
        if merged and num == merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], num)
        else:
            merged.append((num, num))
    return tuple(merged)


def _parse_cell_range_rows(
    cell_range: str,
    max_rows: int,
    *,
    expected_last_col: str,
) -> list[int] | None:
    if not cell_range:
        return None
    rows: list[int] = []
    for part in cell_range.split(","):
        match = _CELL_RANGE_PART_RE.fullmatch(part)
        if match is None:
            return None
        start_col, start_str, end_col, end_str = match.groups()
        if start_col != "A" or end_col != expected_last_col:
            return None
        start = int(start_str)
        end = int(end_str)
        if start < 1 or end < start:
            return None
        # Canonical format_row_ranges output is strictly ascending with merged contiguous runs.
        if rows and start <= rows[-1] + 1:
            return None
        if (len(rows) + (end - start + 1)) > max_rows:
            return None
        rows.extend(range(start, end + 1))
    return rows if rows else None


def _locate_excel_rows_by_range(
    text: str,
    lines: tuple[str, ...],
    cell_range: str,
    block_row_numbers: tuple[int, ...],
    *,
    expected_last_col: str,
) -> ProjectionMatch:
    chunk_lines = [line.rstrip() for line in text.split("\n")]
    if len(chunk_lines) <= 1 and len(lines) > 1:
        return ProjectionMatch(
            status="unavailable",
            reason="table chunk is missing data rows",
        )
    expected_rows = _parse_cell_range_rows(
        cell_range,
        max_rows=len(chunk_lines),
        expected_last_col=expected_last_col,
    )
    if expected_rows is None or len(expected_rows) != len(chunk_lines):
        return ProjectionMatch(
            status="unavailable",
            reason="chunk cell_range does not match the canonical table coordinates",
        )
    if not block_row_numbers or expected_rows[0] != block_row_numbers[0]:
        return ProjectionMatch(
            status="unavailable",
            reason="chunk cell_range must start at the source table header row",
        )
    row_to_line = {row_num: idx + 1 for idx, row_num in enumerate(block_row_numbers)}
    mapped_lines: list[int] = []
    for source_row, expected_text in zip(expected_rows, chunk_lines, strict=True):
        proj_line = row_to_line.get(source_row)
        if proj_line is None or proj_line > len(lines):
            return ProjectionMatch(
                status="unavailable",
                reason="chunk cell_range references a row absent from the reading projection",
            )
        if lines[proj_line - 1].rstrip() != expected_text:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk text does not match the rows named by its cell_range",
            )
        mapped_lines.append(proj_line)
    for idx in range(2, len(mapped_lines)):
        if mapped_lines[idx] != mapped_lines[idx - 1] + 1:
            return ProjectionMatch(
                status="unavailable",
                reason="chunk cell_range data rows are not consecutive in the source table",
            )
    ranges = _merge_line_numbers(mapped_lines)
    reason = "table header and data rows located separately" if len(ranges) > 1 else ""
    return ProjectionMatch(ranges=ranges, status="mapped", reason=reason)


def _locate_table_rows(text: str, lines: tuple[str, ...]) -> ProjectionMatch:
    chunk_lines = [line.rstrip() for line in text.split("\n")]
    if not chunk_lines or not lines:
        return ProjectionMatch(
            status="unavailable",
            reason="table chunk or reading projection is empty",
        )
    header = chunk_lines[0]
    if lines[0].rstrip() != header:
        return ProjectionMatch(
            status="unavailable",
            reason="table chunk header does not match source table header",
        )
    data_rows = chunk_lines[1:]
    if not data_rows:
        if len(lines) > 1:
            return ProjectionMatch(
                status="unavailable",
                reason="table chunk is missing data rows",
            )
        return ProjectionMatch(ranges=((1, 1),), status="mapped")

    width = len(data_rows)
    row_matches = [
        index
        for index in range(1, len(lines) - width + 1)
        if all(lines[index + offset].rstrip() == data_rows[offset] for offset in range(width))
    ]
    if len(row_matches) == 0:
        return ProjectionMatch(
            status="unavailable",
            reason="table chunk rows could not be located in source table",
        )
    if len(row_matches) > 1:
        return ProjectionMatch(
            status="ambiguous",
            reason="table chunk rows appear multiple times in source table",
        )
    data_start = row_matches[0] + 1
    data_end = row_matches[0] + width
    if data_start == 2:
        return ProjectionMatch(ranges=((1, data_end),), status="mapped")
    return ProjectionMatch(
        ranges=((1, 1), (data_start, data_end)),
        status="mapped",
        reason="table header and data rows located separately",
    )


def _locate_pieces(text: str, lines: tuple[str, ...]) -> tuple[tuple[int, int], ...] | None:
    pieces = [piece.strip() for piece in text.split("\n\n") if piece.strip()]
    if len(pieces) < 2:
        return None
    ranges: list[tuple[int, int]] = []
    for piece in pieces:
        found = _find_matches(lines, piece.split("\n"))
        if len(found) != 1:
            return None
        ranges.append(found[0])
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def extract_context_window(
    projection: ReadingProjection,
    chunk: Chunk,
    *,
    before: int = 4,
    after: int = 8,
    max_lines: int = 80,
    max_bytes: int = 32 * 1024,
) -> ReadingContext:
    """Extract bounded surrounding lines for ``chunk`` with ``cited`` highlights."""
    match = locate_chunk_in_projection(chunk, projection)
    if match.status != "mapped" or not match.ranges:
        return ReadingContext(
            status=match.status,
            reading_format=projection.reading_format,
            basis=projection.basis,
            total_lines=projection.total_lines,
            quoted=chunk.text,
            reason=match.reason,
        )

    total = projection.total_lines
    expanded = sorted(
        (max(1, start - max(0, before)), min(total, end + max(0, after)))
        for start, end in match.ranges
    )
    merged: list[list[int]] = []
    for start, end in expanded:
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    windows: list[ContextWindow] = []
    used_lines = 0
    used_bytes = 0
    truncated = False

    for start, end in merged:
        window_lines: list[ContextLine] = []
        for number in range(start, end + 1):
            line_text = projection.lines[number - 1]
            cost = len(line_text.encode("utf-8"))
            if used_lines >= max_lines or used_bytes + cost > max_bytes:
                truncated = True
                break
            used_lines += 1
            used_bytes += cost
            cited = any(c_start <= number <= c_end for c_start, c_end in match.ranges)
            window_lines.append(ContextLine(line=number, text=line_text, cited=cited))
        if len(window_lines) < end - start + 1:
            truncated = True
        if window_lines:
            win_end = start + len(window_lines) - 1
            win_cited = tuple(
                (max(start, c_start), min(win_end, c_end))
                for c_start, c_end in match.ranges
                if c_end >= start and c_start <= win_end
            )
            windows.append(
                ContextWindow(
                    start_line=start,
                    end_line=win_end,
                    cited_ranges=win_cited,
                    lines=tuple(window_lines),
                )
            )

    return ReadingContext(
        status="mapped",
        reading_format=projection.reading_format,
        basis=projection.basis,
        total_lines=total,
        quoted=chunk.text,
        cited_ranges=match.ranges,
        windows=tuple(windows),
        truncated=truncated,
        reason=match.reason,
    )


__all__ = [
    "ContextLine",
    "ContextWindow",
    "ProjectionMatch",
    "ReadingContext",
    "ReadingProjection",
    "build_reading_projection",
    "extract_context_window",
    "locate_chunk_in_projection",
    "normalize_text",
]
