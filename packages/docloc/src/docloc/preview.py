"""Deterministic reading projections and bounded chunk preview context windows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from docloc.models import Chunk, LocatorKind, ParsedDocument

ProjectionStatus = Literal["mapped", "ambiguous", "unavailable"]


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
    block_sheets: tuple[tuple[int, str], ...] = ()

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
        return ReadingProjection(
            text=normalized,
            reading_format=fmt,
            lines=tuple(normalized.split("\n")) if normalized else (),
            basis="parser-reading-text",
        )

    parts: list[str] = []
    block_spans: list[tuple[int, int, int]] = []
    block_sheets: list[tuple[int, str]] = []
    current_line = 1
    for block_index, block in enumerate(document.blocks):
        if not block.text.strip():
            continue
        normalized_block = normalize_text(block.text)
        line_count = normalized_block.count("\n") + 1
        start_line = current_line
        end_line = current_line + line_count - 1
        block_spans.append((block_index, start_line, end_line))
        if block.locator.sheet is not None:
            block_sheets.append((block_index, block.locator.sheet))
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
        block_sheets=tuple(block_sheets),
    )


def _shift_ranges(
    ranges: tuple[tuple[int, int], ...],
    offset: int,
) -> tuple[tuple[int, int], ...]:
    if offset == 0:
        return ranges
    return tuple((start + offset, end + offset) for start, end in ranges)


def locate_chunk_in_projection(chunk: Chunk, projection: ReadingProjection) -> ProjectionMatch:
    """Locate a chunk in ``projection`` using proof-based matching (never guessing)."""
    text = normalize_text(chunk.text).strip("\n")
    if not text:
        return ProjectionMatch(status="unavailable", reason="chunk text is empty")

    lines = projection.lines
    if not lines:
        return ProjectionMatch(status="unavailable", reason="reading projection is empty")

    start = chunk.locator.start_line
    if (
        projection.basis == "parser-reading-text"
        and chunk.locator.kind in {LocatorKind.TEXT_LINES, LocatorKind.MARKDOWN_LINES}
        and start is not None
    ):
        end = start + text.count("\n")
        if (
            end <= len(lines)
            and chunk.locator.end_line in {None, end}
            and _find_inline_matches(lines[start - 1 : end], text)
        ):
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
        if chunk.locator.sheet is not None:
            sheet_map = dict(projection.block_sheets)
            block_sheet = sheet_map.get(chunk.block_index)
            if block_sheet is not None and block_sheet != chunk.locator.sheet:
                return ProjectionMatch(
                    status="unavailable",
                    reason="chunk sheet does not match its source block",
                )
        span_start, span_end = span
        search_lines = lines[span_start - 1 : span_end]
        line_offset = span_start - 1

    matches = _find_inline_matches(search_lines, text)
    if len(matches) == 1:
        return ProjectionMatch(
            ranges=_shift_ranges((matches[0],), line_offset),
            status="mapped",
        )
    if matches:
        return ProjectionMatch(
            status="ambiguous",
            reason="chunk text appears multiple times in the projection",
        )

    table_match = _locate_table_rows(text, search_lines)
    if table_match is not None:
        return ProjectionMatch(
            ranges=_shift_ranges(table_match.ranges, line_offset),
            status=table_match.status,
            reason=table_match.reason,
        )

    pieces = _locate_pieces(text, search_lines)
    if pieces is not None:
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
    wanted = [line.rstrip() for line in text.split("\n")]
    width = len(wanted)
    matches: list[tuple[int, int]] = []
    for index, line in enumerate(lines):
        if index + width > len(lines):
            break
        if width == 1:
            pos = line.find(wanted[0])
            while pos != -1:
                matches.append((index + 1, index + 1))
                pos = line.find(wanted[0], pos + 1)
        elif (
            line.rstrip().endswith(wanted[0])
            and lines[index + width - 1].startswith(wanted[-1])
            and [item.rstrip() for item in lines[index + 1 : index + width - 1]] == wanted[1:-1]
        ):
            matches.append((index + 1, index + width))
    return matches


def _locate_table_rows(text: str, lines: tuple[str, ...]) -> ProjectionMatch | None:
    parts = [line.strip() for line in text.split("\n") if line.strip()]
    if len(parts) < 2:
        return None
    header, data_rows = parts[0], parts[1:]
    width = len(data_rows)
    row_matches = [
        index
        for index in range(0, len(lines) - width + 1)
        if all(lines[index + offset].strip() == data_rows[offset] for offset in range(width))
    ]
    if len(row_matches) != 1:
        return None
    data_start_idx = row_matches[0]
    header_idx = next(
        (idx for idx in range(data_start_idx - 1, -1, -1) if lines[idx].strip() == header),
        None,
    )
    if header_idx is None:
        return None
    header_line = header_idx + 1
    data_start = data_start_idx + 1
    data_end = data_start_idx + width
    if header_line == data_start - 1:
        return ProjectionMatch(ranges=((header_line, data_end),), status="mapped")
    return ProjectionMatch(
        ranges=((header_line, header_line), (data_start, data_end)),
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
