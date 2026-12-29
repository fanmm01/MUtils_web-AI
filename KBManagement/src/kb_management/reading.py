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

from docloc.models import (
    TABLE_LOCATOR_KINDS,
)
from docloc.models import (
    Chunk as DoclocChunk,
)
from docloc.models import (
    Locator as DoclocLocator,
)
from docloc.models import (
    LocatorKind as DoclocLocatorKind,
)
from docloc.preview import (
    ReadingProjection as DoclocReadingProjection,
)
from docloc.preview import (
    locate_chunk_in_projection,
    normalize_text,
)
from qa_contracts.answers import (
    CitationReadingContext,
    ReadingContextLine,
    ReadingContextWindow,
)
from qa_contracts.knowledge import Chunk, ContentKind, LocatorKind, Revision

PROJECTION_VERSION = "reading-v1"
DEFAULT_BEFORE = 4
DEFAULT_AFTER = 8
MAX_CONTEXT_LINES = 80
MAX_CONTEXT_BYTES = 32 * 1024
PREVIEW_LINES = 12

_MARKDOWN_SUFFIXES = (".md", ".markdown")
_TABLE_LOCATOR_KINDS: frozenset[LocatorKind] = frozenset(
    LocatorKind(kind.value) for kind in TABLE_LOCATOR_KINDS
)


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
    docloc_projection: DoclocReadingProjection | None = None
    _chunks_by_id: dict[str, Chunk] = field(default_factory=dict, repr=False)

    @property
    def total_lines(self) -> int:
        return len(self.lines)

    def located(self, chunk_id: str) -> ChunkLocation:
        cached = self.locations.get(chunk_id)
        if cached is not None:
            return cached
        chunk = self._chunks_by_id.get(chunk_id)
        if chunk is None or not self.text.strip():
            return ChunkLocation()
        location = locate_chunk(
            chunk,
            self.lines,
            docloc_projection=self.docloc_projection,
            reading_format=self.reading_format,
            basis=self.basis,
        )
        self.locations[chunk_id] = location
        return location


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
    revision: Revision,
    chunks: list[Chunk],
    *,
    reading_format: str = "",
    docloc_projection: DoclocReadingProjection | None = None,
) -> ReadingProjection:
    text = normalize_text(revision.normalized_text)
    fmt = projection_format(revision, fallback=reading_format)
    projection = ReadingProjection(
        text=text,
        reading_format=fmt,
        lines=text.split("\n") if text else [],
        basis="fixed-revision-normalized-text",
        docloc_projection=docloc_projection,
    )
    if not text.strip():
        return projection
    projection._chunks_by_id = {
        chunk.chunk_id: chunk
        for chunk in chunks
        if chunk.revision_id == revision.revision_id
    }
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
    projection._chunks_by_id = {
        chunk.chunk_id: chunk
        for chunk in chunks
        if chunk.revision_id == revision.revision_id
    }
    return projection


def _docloc_locator_and_table(chunk: Chunk) -> tuple[DoclocLocator, int | None] | None:
    if chunk.locator.kind == LocatorKind.QA_FIELDS:
        return None
    loc = chunk.locator
    if loc.kind == LocatorKind.WORD_TABLE:
        table_idx = loc.table if loc.table is not None else loc.paragraph
        paragraph = None
    else:
        table_idx = loc.table
        paragraph = loc.paragraph
    return (
        DoclocLocator(
            kind=DoclocLocatorKind(loc.kind.value),
            start_line=loc.start_line,
            end_line=loc.end_line,
            page=loc.page,
            sheet=loc.sheet,
            cell_range=loc.cell_range,
            paragraph=paragraph,
            table=table_idx,
            heading=loc.heading,
        ),
        table_idx,
    )


def _resolve_docloc_block_index(
    chunk: Chunk,
    projection: DoclocReadingProjection,
    table_idx: int | None,
    explicit_block_index: int | None,
) -> int | None:
    if explicit_block_index is not None:
        return explicit_block_index
    if projection.basis != "joined-blocks" or not projection.block_spans:
        return None
    candidates = {span[0] for span in projection.block_spans}
    table_map = dict(projection.block_tables)
    applied = False
    if chunk.locator.sheet is not None:
        sheet_map = dict(projection.block_sheets)
        candidates = {idx for idx in candidates if sheet_map.get(idx) == chunk.locator.sheet}
        applied = True
    if chunk.locator.page is not None:
        page_map = dict(projection.block_pages)
        candidates = {idx for idx in candidates if page_map.get(idx) == chunk.locator.page}
        applied = True
    if table_idx is not None:
        candidates = {idx for idx in candidates if table_map.get(idx) == table_idx}
        applied = True
    elif chunk.locator.kind not in _TABLE_LOCATOR_KINDS and applied:
        candidates = {idx for idx in candidates if idx not in table_map}
    if applied and len(candidates) == 1:
        return next(iter(candidates))
    return None


def _locate_via_docloc(
    chunk: Chunk,
    projection: DoclocReadingProjection,
    *,
    block_index: int | None = None,
) -> ChunkLocation | None:
    converted = _docloc_locator_and_table(chunk)
    if converted is None:
        return None
    docloc_locator, table_idx = converted
    resolved_index = _resolve_docloc_block_index(chunk, projection, table_idx, block_index)
    if resolved_index is None:
        return None
    docloc_chunk = DoclocChunk(
        chunk_id=chunk.chunk_id,
        ordinal=chunk.ordinal,
        text=chunk.text,
        content_hash=chunk.content_hash,
        locator=docloc_locator,
        block_index=resolved_index,
    )
    match = locate_chunk_in_projection(docloc_chunk, projection)
    return ChunkLocation(ranges=match.ranges, status=match.status, message=match.reason)


def locate_chunk(
    chunk: Chunk,
    lines: list[str],
    *,
    docloc_projection: DoclocReadingProjection | None = None,
    block_index: int | None = None,
    reading_format: str = "",
    basis: str = "",
) -> ChunkLocation:
    """Map one chunk to reading lines using only the stored projection.

    A unique exact occurrence is a proof. Repeated occurrences are ambiguous
    unless the chunk's own source line locator identifies the intended one and
    that line actually contains the chunk. A table chunk repeats its header; the
    header and the data row are returned as separate ranges instead of inventing
    one contiguous range that does not exist.
    """

    text = normalize_text(chunk.text).strip("\n")
    if not text.strip():
        return ChunkLocation(status="unavailable", message="引用文本为空，无法定位阅读正文。")
    if docloc_projection is not None:
        delegated = _locate_via_docloc(chunk, docloc_projection, block_index=block_index)
        if delegated is not None:
            return delegated
    is_table_kind = chunk.locator.kind in _TABLE_LOCATOR_KINDS
    if is_table_kind:
        table = _locate_table_row(chunk, lines)
        if table is not None:
            return table
    matches = _find_matches(lines, text.split("\n"))
    if len(matches) == 1:
        start, end = matches[0]
        return ChunkLocation(ranges=((start, end),), status="mapped")
    if len(matches) > 1:
        hinted = _hint_from_locator(
            chunk, lines, text, reading_format=reading_format, basis=basis
        )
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
        offset = _fenced_code_line_offset(
            chunk, lines, reading_format=reading_format, basis=basis
        )
        if chunk.locator.start_line is not None and chunk.locator.end_line is not None:
            hinted = (chunk.locator.start_line + offset, chunk.locator.end_line + offset)
            if partial.count(hinted) == 1:
                return ChunkLocation(ranges=(hinted,), status="mapped")
        return ChunkLocation(
            status="ambiguous", message="该引文在固定正文中有多处匹配，无法确认高亮位置。"
        )
    if not is_table_kind:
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
    if not text.strip():
        return []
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
        else:
            first_ok = line.rstrip().endswith(wanted[0]) if wanted[0] else not line.strip()
            last_line = lines[index + width - 1]
            last_ok = last_line.startswith(wanted[-1]) if wanted[-1] else not last_line.strip()
            if (
                first_ok
                and last_ok
                and [item.rstrip() for item in lines[index + 1 : index + width - 1]]
                == wanted[1:-1]
            ):
                matches.append((index + 1, index + width))
    return matches


def _is_single_fenced_code_wrapper(lines: list[str]) -> bool:
    """Detect the single ```` ```lang ... ``` ```` wrapper emitted by ``code_document``."""
    if len(lines) < 3:
        return False
    close_index = len(lines) - 2 if lines[-1] == "" else len(lines) - 1
    if close_index < 2:
        return False
    opening = lines[0]
    fence_len = len(opening) - len(opening.lstrip("`"))
    if fence_len < 3:
        return False
    fence = "`" * fence_len
    lang = opening[fence_len:]
    if not lang or any(ch.isspace() or ch == "`" for ch in lang):
        return False
    if lines[close_index] != fence:
        return False
    return not any(line.rstrip() == fence for line in lines[1:close_index])


def _fenced_code_line_offset(
    chunk: Chunk,
    lines: list[str],
    *,
    reading_format: str = "",
    basis: str = "",
) -> int:
    if (
        reading_format == "markdown"
        and basis in {"", "sealed-parser-reading-text"}
        and chunk.locator.kind == LocatorKind.TEXT_LINES
        and _is_single_fenced_code_wrapper(lines)
    ):
        return 1
    return 0


def _hint_from_locator(
    chunk: Chunk,
    lines: list[str],
    text: str,
    *,
    reading_format: str = "",
    basis: str = "",
) -> tuple[int, int] | None:
    start = chunk.locator.start_line
    if start is None or start < 1:
        return None
    start += _fenced_code_line_offset(
        chunk, lines, reading_format=reading_format, basis=basis
    )
    if start > len(lines):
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
    """Locate a header-repeated table chunk within contiguous table blocks.

    Works for single-row and multi-row table chunks at any depth inside a table
    (Excel, CSV/TSV, Word, PPTX, HTML, EPUB, CHM) without guessing across
    duplicate rows.
    """
    parts = [line.rstrip() for line in normalize_text(chunk.text).split("\n") if line.strip()]
    if len(parts) < 2:
        return None
    header = parts[0]
    data_rows = parts[1:]
    width = len(data_rows)

    # Partition projection lines into contiguous non-blank blocks (each table is one block).
    matches: list[tuple[int, int, int]] = []
    block_start = 0
    total = len(lines)
    while block_start < total:
        while block_start < total and not lines[block_start].strip():
            block_start += 1
        if block_start >= total:
            break
        block_end = block_start
        while block_end < total and lines[block_end].strip():
            block_end += 1
        last_header_idx: int | None = None
        for row_idx in range(block_start, block_end - width + 1):
            if last_header_idx is not None and all(
                lines[row_idx + offset].rstrip() == data_rows[offset]
                for offset in range(width)
            ):
                matches.append((last_header_idx + 1, row_idx + 1, row_idx + width))
            if lines[row_idx].rstrip() == header:
                last_header_idx = row_idx
        block_start = block_end

    if len(matches) == 0:
        return None
    if len(matches) > 1:
        return ChunkLocation(
            status="ambiguous",
            message="该表格引文在固定正文中出现多次，无法确认高亮位置。",
        )
    header_line, data_start, data_end = matches[0]
    if data_start == header_line + 1:
        return ChunkLocation(ranges=((header_line, data_end),), status="mapped")
    return ChunkLocation(
        ranges=((header_line, header_line), (data_start, data_end)),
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
