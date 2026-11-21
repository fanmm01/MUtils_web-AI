"""Deterministic reading projections over one immutable revision.

A citation's ``locator`` describes the *source* file (original line, page,
paragraph or cell range). The stored ``Revision.normalized_text`` is a different
projection: parsing joins blocks and may remove blank lines. This module builds
the display text and maps each chunk back onto it without pretending the two
coordinate systems are the same.

The projection is derived only from the pinned revision and its chunks. It never
reads the current source file, so a later edit cannot change what an old citation
shows.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from qa_contracts.answers import (
    CitationReadingContext,
    ReadingContextLine,
    ReadingContextWindow,
)
from qa_contracts.knowledge import Chunk, ContentKind, Revision

PROJECTION_VERSION = "reading-v1"
DEFAULT_BEFORE = 4
DEFAULT_AFTER = 8
MAX_CONTEXT_LINES = 80
MAX_CONTEXT_BYTES = 32 * 1024
PREVIEW_LINES = 12

_MARKDOWN_SUFFIXES = (".md", ".markdown", ".mdown", ".mkd")


@dataclass(frozen=True, slots=True)
class ChunkLocation:
    """Where a chunk's text appears in the reading projection."""

    ranges: tuple[tuple[int, int], ...] = ()
    status: str = "unavailable"
    message: str = ""


@dataclass(slots=True)
class ReadingProjection:
    text: str
    reading_format: str
    lines: list[str]
    basis: str
    locations: dict[str, ChunkLocation] = field(default_factory=dict)

    @property
    def total_lines(self) -> int:
        return len(self.lines)

    def located(self, chunk_id: str) -> ChunkLocation:
        return self.locations.get(chunk_id, ChunkLocation())


def normalize_text(text: str) -> str:
    """One newline convention; no other content change."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def projection_format(revision: Revision, *, fallback: str = "") -> str:
    if revision.content_kind == ContentKind.QA_PAIR:
        return "qa"
    suffix = (revision.relative_path or "").lower()
    if suffix.endswith(_MARKDOWN_SUFFIXES):
        return "markdown"
    if fallback in {"markdown", "text", "qa"}:
        return fallback
    return "text"


def build_projection(
    revision: Revision, chunks: list[Chunk], *, reading_format: str = ""
) -> ReadingProjection:
    text = normalize_text(revision.normalized_text)
    fmt = projection_format(revision, fallback=reading_format)
    projection = ReadingProjection(
        text=text,
        reading_format=fmt,
        lines=text.split("\n") if text else [],
        basis="fixed-revision-normalized-text",
    )
    if not text.strip():
        return projection
    for chunk in chunks:
        if chunk.revision_id != revision.revision_id:
            continue
        projection.locations[chunk.chunk_id] = locate_chunk(chunk, projection.lines)
    return projection


def build_projection_from_text(
    revision: Revision,
    chunks: list[Chunk],
    *,
    text: str,
    reading_format: str = "",
) -> ReadingProjection:
    """Projection over a sealed reading text preserved at import time.

    The text belongs to this exact revision (the caller verifies the digest).
    Chunk locating uses the same proof-based rules as the fallback projection;
    no chunk identity is rewritten.
    """
    normalized = normalize_text(text)
    projection = ReadingProjection(
        text=normalized,
        reading_format=projection_format(revision, fallback=reading_format),
        lines=normalized.split("\n") if normalized else [],
        basis="sealed-parser-reading-text",
    )
    if not normalized.strip():
        return build_projection(revision, chunks)
    for chunk in chunks:
        if chunk.revision_id != revision.revision_id:
            continue
        projection.locations[chunk.chunk_id] = locate_chunk(chunk, projection.lines)
    return projection


def locate_chunk(chunk: Chunk, lines: list[str]) -> ChunkLocation:
    """Map one chunk to reading lines using only the stored projection.

    A unique exact occurrence is a proof. Repeated occurrences are ambiguous
    unless the chunk's own source line locator identifies the intended one and
    that line actually contains the chunk. A table chunk repeats its header; the
    header and the data row are returned as separate ranges instead of inventing
    one contiguous range that does not exist.
    """

    text = normalize_text(chunk.text).strip("\n")
    if not text:
        return ChunkLocation(status="unavailable", message="引用文本为空，无法定位阅读正文。")
    matches = _find_matches(lines, text.split("\n"))
    if len(matches) == 1:
        start, end = matches[0]
        return ChunkLocation(ranges=((start, end),), status="mapped")
    if len(matches) > 1:
        hinted = _hint_from_locator(chunk, lines, text)
        if hinted is not None:
            return ChunkLocation(ranges=(hinted,), status="mapped")
        return ChunkLocation(
            status="ambiguous",
            message="该引文在固定正文中出现多次，无法仅凭已保存位置确定是哪一处。",
        )
    # Token boundaries can start and end within the original source lines.
    # Match the entire excerpt verbatim, then project it onto those lines.
    partial = _find_inline_matches(lines, text)
    if len(partial) == 1:
        return ChunkLocation(ranges=(partial[0],), status="mapped")
    if partial:
        hinted = (chunk.locator.start_line, chunk.locator.end_line)
        if partial.count(hinted) == 1:
            return ChunkLocation(ranges=(hinted,), status="mapped")
        return ChunkLocation(
            status="ambiguous", message="该引文在固定正文中有多处匹配，无法确认高亮位置。"
        )
    table = _locate_table_row(chunk, lines)
    if table is not None:
        return table
    pieces = _locate_pieces(text, lines)
    if pieces is not None:
        return ChunkLocation(
            ranges=pieces,
            status="mapped",
            message="引用文本由固定正文中的多个片段组成，已分别标出。",
        )
    return ChunkLocation(
        status="unavailable",
        message="固定正文中找不到该引文的连续片段，可能来自表格重复表头或已归一化的排版。",
    )


def _find_matches(lines: list[str], needle: list[str]) -> list[tuple[int, int]]:
    """All 1-based line ranges equal to ``needle`` after trailing-space trim."""
    wanted = [line.rstrip() for line in needle]
    width = len(wanted)
    if width == 0 or width > len(lines):
        return []
    found: list[tuple[int, int]] = []
    for start in range(0, len(lines) - width + 1):
        if all(lines[start + offset].rstrip() == wanted[offset] for offset in range(width)):
            found.append((start + 1, start + width))
    return found


def _find_inline_matches(lines: list[str], text: str) -> list[tuple[int, int]]:
    wanted = [line.rstrip() for line in text.split("\n")]
    width = len(wanted)
    matches: list[tuple[int, int]] = []
    for index, line in enumerate(lines):
        if index + width > len(lines):
            break
        if width == 1:
            start = line.find(wanted[0])
            while start != -1:
                matches.append((index + 1, index + 1))
                start = line.find(wanted[0], start + 1)
        elif (
            line.rstrip().endswith(wanted[0])
            and lines[index + width - 1].startswith(wanted[-1])
            and [item.rstrip() for item in lines[index + 1 : index + width - 1]]
            == wanted[1:-1]
        ):
            matches.append((index + 1, index + width))
    return matches


def _hint_from_locator(
    chunk: Chunk, lines: list[str], text: str
) -> tuple[int, int] | None:
    start = chunk.locator.start_line
    if start is None or start < 1 or start > len(lines):
        return None
    wanted = text.split("\n")
    if start - 1 + len(wanted) > len(lines):
        return None
    if all(
        lines[start - 1 + offset].rstrip() == wanted[offset].rstrip()
        for offset in range(len(wanted))
    ):
        return (start, start + len(wanted) - 1)
    # The source locator may describe the original file rather than the
    # normalized projection; only accept it when the text really matches.
    return None


def _locate_pieces(
    text: str, lines: list[str]
) -> tuple[tuple[int, int], ...] | None:
    """Locate a chunk whose stored text joins two source passages.

    A normalized chunk may contain a heading or two source blocks joined by the
    parser. Splitting on blank lines and locating every non-empty piece is only
    accepted when each piece occurs exactly once; repeated text remains
    ambiguous rather than being guessed.
    """
    pieces = [piece.strip() for piece in text.split("\n\n") if piece.strip()]
    if len(pieces) < 2:
        return None
    ranges: list[tuple[int, int]] = []
    for piece in pieces:
        matches = _find_matches(lines, piece.split("\n"))
        if len(matches) != 1:
            return None
        ranges.append(matches[0])
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _locate_table_row(chunk: Chunk, lines: list[str]) -> ChunkLocation | None:
    parts = [line for line in normalize_text(chunk.text).split("\n") if line.strip()]
    if len(parts) < 2:
        return None
    header, row = parts[0].strip(), parts[1].strip()
    row_matches = [index for index, line in enumerate(lines) if line.strip() == row]
    if len(row_matches) != 1:
        return None
    row_index = row_matches[0]
    header_index = next(
        (
            index
            for index in range(row_index - 1, max(-1, row_index - 3), -1)
            if lines[index].strip() == header
        ),
        None,
    )
    if header_index is None:
        return None
    return ChunkLocation(
        ranges=((header_index + 1, header_index + 1), (row_index + 1, row_index + 1)),
        status="mapped",
        message="表格引用：表头与数据行在阅读正文中是分开的两处。",
    )


def build_context(
    projection: ReadingProjection,
    chunk: Chunk | None,
    *,
    quoted: str = "",
    before: int = DEFAULT_BEFORE,
    after: int = DEFAULT_AFTER,
    max_lines: int = MAX_CONTEXT_LINES,
    max_bytes: int = MAX_CONTEXT_BYTES,
) -> CitationReadingContext:
    """Bounded context for one chunk, or a preview when ``chunk`` is None."""
    if chunk is None:
        return preview_context(projection, max_lines=max_lines, max_bytes=max_bytes)
    location = projection.located(chunk.chunk_id)
    if location.status != "mapped" or not location.ranges:
        return CitationReadingContext(
            projection_version=PROJECTION_VERSION,
            status=_status(location.status),
            basis=projection.basis,
            message=location.message or "无法精确定位该引用的上下文。",
            quoted=quoted or chunk.text,
            reading_format=_format_value(projection.reading_format),
            total_lines=projection.total_lines,
        )
    return context_from_ranges(
        projection,
        list(location.ranges),
        quoted=quoted or chunk.text,
        before=before,
        after=after,
        max_lines=max_lines,
        max_bytes=max_bytes,
        message=location.message,
    )


def preview_context(
    projection: ReadingProjection,
    *,
    lines: int = PREVIEW_LINES,
    max_lines: int = MAX_CONTEXT_LINES,
    max_bytes: int = MAX_CONTEXT_BYTES,
) -> CitationReadingContext:
    """The first lines of an explicit revision, used by document lists."""
    limit = min(max(1, lines), max_lines, max(0, projection.total_lines))
    if limit == 0:
        return CitationReadingContext(
            projection_version=PROJECTION_VERSION,
            status="unavailable",
            basis=projection.basis,
            message="该修订没有可阅读的正文。",
            reading_format=_format_value(projection.reading_format),
        )
    windows, truncated = _windows(
        projection, [(1, limit)], [], before=0, after=0,
        max_lines=max_lines, max_bytes=max_bytes,
    )
    return CitationReadingContext(
        projection_version=PROJECTION_VERSION,
        status="mapped",
        basis=projection.basis,
        message="文档开头预览。",
        reading_format=_format_value(projection.reading_format),
        windows=windows,
        total_lines=projection.total_lines,
        truncated=truncated or limit < projection.total_lines,
    )


def context_from_ranges(
    projection: ReadingProjection,
    ranges: list[tuple[int, int]],
    *,
    quoted: str = "",
    before: int = DEFAULT_BEFORE,
    after: int = DEFAULT_AFTER,
    max_lines: int = MAX_CONTEXT_LINES,
    max_bytes: int = MAX_CONTEXT_BYTES,
    message: str = "",
) -> CitationReadingContext:
    clipped: list[tuple[int, int]] = []
    for start, end in ranges:
        if projection.total_lines == 0:
            continue
        start = max(1, min(start, projection.total_lines))
        end = max(start, min(end, projection.total_lines))
        clipped.append((start, end))
    windows, truncated = _windows(
        projection,
        [(start, end) for start, end in clipped],
        clipped,
        before=before,
        after=after,
        max_lines=max_lines,
        max_bytes=max_bytes,
    )
    if not clipped:
        return preview_context(projection, max_lines=max_lines, max_bytes=max_bytes)
    return CitationReadingContext(
        projection_version=PROJECTION_VERSION,
        status="mapped",
        basis=projection.basis,
        message=message,
        quoted=quoted,
        reading_format=_format_value(projection.reading_format),
        cited_ranges=clipped,
        windows=windows,
        total_lines=projection.total_lines,
        truncated=truncated,
    )


def _windows(
    projection: ReadingProjection,
    ranges: list[tuple[int, int]],
    cited_ranges: list[tuple[int, int]],
    *,
    before: int,
    after: int,
    max_lines: int,
    max_bytes: int,
) -> tuple[list[ReadingContextWindow], bool]:
    total = projection.total_lines
    if total == 0 or not ranges:
        return [], False
    expanded = sorted(
        (max(1, start - before), min(total, end + after)) for start, end in ranges
    )
    merged: list[list[int]] = []
    for start, end in expanded:
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    windows: list[ReadingContextWindow] = []
    used_lines = 0
    used_bytes = 0
    truncated = False
    for start, end in merged:
        lines: list[ReadingContextLine] = []
        for number in range(start, end + 1):
            text = projection.lines[number - 1]
            cost = len(text.encode("utf-8"))
            if used_lines >= max_lines or used_bytes + cost > max_bytes:
                truncated = True
                break
            used_lines += 1
            used_bytes += cost
            lines.append(
                ReadingContextLine(
                    line=number,
                    text=text,
                    cited=_covered(number, cited_ranges),
                )
            )
        if len(lines) < end - start + 1:
            truncated = True
        if lines:
            windows.append(
                ReadingContextWindow(
                    start_line=start,
                    end_line=start + len(lines) - 1,
                    cited_ranges=[
                        (max(start, s), min(start + len(lines) - 1, e))
                        for s, e in cited_ranges
                        if e >= start and s <= start + len(lines) - 1
                    ],
                    lines=lines,
                )
            )
    return windows, truncated


def _covered(number: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start <= number <= end for start, end in ranges)


def _status(value: str) -> str:
    return value if value in {"mapped", "ambiguous", "unavailable"} else "unavailable"


def _format_value(value: str) -> str:
    return value if value in {"markdown", "text", "qa"} else "unavailable"
