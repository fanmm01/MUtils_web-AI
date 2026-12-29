"""Structure-aware, deterministic chunking with verifiable source locators."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import replace

from docloc.errors import ProvenanceError
from docloc.models import (
    ATX_HEADING_RE,
    MAX_HEADING_CHARS,
    TABLE_LOCATOR_KINDS,
    Chunk,
    ChunkOptions,
    Locator,
    LocatorKind,
    ParsedBlock,
    ParsedDocument,
    TableRow,
)
from docloc.parsers.xlsx import col_letter, format_row_ranges

_HAN = re.compile(r"[\u3400-\u9fff]")
_ASCII_TOKENS = re.compile(r"[A-Za-z0-9_]+(?:[-./][A-Za-z0-9_]+)*|[^\w\s]")
_LINE_KINDS = frozenset({LocatorKind.TEXT_LINES, LocatorKind.MARKDOWN_LINES})


def _is_word_character(char: str) -> bool:
    return (char.isalnum() or char == "_") and _HAN.fullmatch(char) is None


def _token_spans(text: str) -> Iterator[tuple[int, int]]:
    if text.isascii():
        yield from (match.span() for match in _ASCII_TOKENS.finditer(text))
        return

    # Keep Unicode words and their combining marks together. Han characters
    # stay separate, and separators inside technical identifiers stay attached.
    position = 0
    while position < len(text):
        start = position
        char = text[position]
        position += 1
        if char.isspace():
            continue
        if _is_word_character(char):
            while position < len(text):
                next_char = text[position]
                if _is_word_character(next_char) or unicodedata.category(next_char).startswith("M"):
                    position += 1
                elif (
                    next_char in "-./"
                    and position + 1 < len(text)
                    and _is_word_character(text[position + 1])
                ):
                    position += 2
                else:
                    break
        elif _HAN.fullmatch(char):
            while position < len(text) and unicodedata.category(text[position]).startswith("M"):
                position += 1
        yield start, position


def count_tokens(text: str) -> int:
    """Count Unicode text tokens for the chunk budget."""
    return sum(1 for _ in _token_spans(text))


def _indexable(piece: str, min_word_ratio: float) -> bool:
    if not piece:
        return False
    if min_word_ratio <= 0.0:
        return True
    alnum = sum(1 for char in piece if char.isalnum())
    return alnum / len(piece) >= min_word_ratio


def _pieces(
    text: str, options: ChunkOptions, spans: list[tuple[int, int]]
) -> list[tuple[str, int, int]]:
    step = options.target_tokens - options.overlap_tokens
    pieces: list[tuple[str, int, int]] = []
    for start in range(0, len(spans), step):
        end = min(start + options.target_tokens, len(spans))
        raw_start = spans[start][0]
        raw_end = spans[end - 1][1]
        raw = text[raw_start:raw_end]

        left_trim = len(raw) - len(raw.lstrip())
        trimmed = raw[left_trim:].rstrip()
        char_start = raw_start + left_trim
        char_end = char_start + len(trimmed)
        piece = text[char_start:char_end]

        if _indexable(piece, options.min_word_ratio):
            pieces.append((piece, char_start, char_end))
        if end == len(spans):
            break
    return pieces


def _table_rows(block: ParsedBlock) -> tuple[tuple[TableRow, ...], bool]:
    if block.rows:
        return block.rows, True
    synthetic: list[TableRow] = []
    for line in block.text.splitlines():
        stripped = line.rstrip()
        if not stripped:
            continue
        synthetic.append(TableRow(row_number=len(synthetic) + 1, cells=tuple(stripped.split("\t"))))
    return tuple(synthetic), False


def _validate_excel_row_numbers(rows: tuple[TableRow, ...]) -> None:
    prev = 0
    for row in rows:
        if row.row_number <= prev:
            raise ProvenanceError(
                "EXCEL_RANGE table rows must have strictly increasing row_number values"
            )
        prev = row.row_number


def _excel_cell_range(rows: tuple[TableRow, ...], data_rows: list[TableRow]) -> str:
    _validate_excel_row_numbers(rows)
    width = max(1, max(len(row.cells) for row in rows))
    return format_row_ranges([rows[0], *data_rows], col_letter(width - 1))


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_chunk(
    text: str,
    locator: Locator,
    *,
    block_index: int,
    ordinal: int,
    document_id: str | None,
) -> Chunk:
    digest = _content_hash(text)
    doc_key = "\x00none" if document_id is None else f"\x01{document_id}"
    identity = hashlib.sha256(f"{doc_key}\0{ordinal}\0{digest}".encode()).hexdigest()
    return Chunk(
        chunk_id=identity,
        ordinal=ordinal,
        text=text,
        content_hash=digest,
        locator=locator,
        block_index=block_index,
        document_id=document_id,
    )


class Chunker:
    """Split a :class:`ParsedDocument` into deterministic, located chunks."""

    _token_spans = staticmethod(_token_spans)

    def split(
        self,
        document: ParsedDocument,
        options: ChunkOptions | None = None,
        *,
        document_id: str | None = None,
    ) -> list[Chunk]:
        resolved = options or ChunkOptions()
        chunks: list[Chunk] = []

        for block_index, block in enumerate(document.blocks):
            if block.locator.kind in TABLE_LOCATOR_KINDS:
                chunks.extend(
                    self.split_table(
                        block,
                        resolved,
                        block_index=block_index,
                        start_ordinal=len(chunks),
                        document_id=document_id,
                    )
                )
                continue

            # Never cross source blocks: a chunk's locator must truthfully cover
            # every character it contains.
            base_line = block.locator.start_line or 1
            spans = list(self._token_spans(block.text))
            for piece, char_start, char_end in _pieces(block.text, resolved, spans):
                locator = replace(block.locator, char_start=char_start, char_end=char_end)
                if locator.kind in _LINE_KINDS:
                    start_line = base_line + block.text.count("\n", 0, char_start)
                    end_line = base_line + block.text.count("\n", 0, char_end)
                    locator = replace(locator, start_line=start_line, end_line=end_line)
                chunks.append(
                    _make_chunk(
                        piece,
                        locator,
                        block_index=block_index,
                        ordinal=len(chunks),
                        document_id=document_id,
                    )
                )
        return chunks

    def split_table(
        self,
        block: ParsedBlock,
        options: ChunkOptions,
        *,
        block_index: int = 0,
        start_ordinal: int = 0,
        document_id: str | None = None,
    ) -> list[Chunk]:
        """Keep table rows together with their header; never invent coordinates."""
        rows, has_real_rows = _table_rows(block)
        if not rows:
            return []

        header = rows[0]
        data_rows = list(rows[1:])
        header_text = header.text
        header_tokens = count_tokens(header_text)

        groups: list[list[TableRow]]
        if not data_rows:
            groups = [[]]
        elif options.table_mode == "row":
            groups = [[row] for row in data_rows]
        else:
            groups = []
            current: list[TableRow] = []
            current_tokens = 0
            for row in data_rows:
                row_tokens = count_tokens(row.text)
                if current and header_tokens + current_tokens + row_tokens > options.target_tokens:
                    groups.append(current)
                    current = []
                    current_tokens = 0
                current.append(row)
                current_tokens += row_tokens
            if current:
                groups.append(current)

        use_excel_range = has_real_rows and block.locator.kind == LocatorKind.EXCEL_RANGE
        if use_excel_range:
            _validate_excel_row_numbers(rows)
        chunks: list[Chunk] = []
        for offset, group in enumerate(groups):
            text = "\n".join([header_text, *(row.text for row in group)])
            locator = replace(block.locator, char_start=None, char_end=None)
            if use_excel_range:
                locator = replace(locator, cell_range=_excel_cell_range(rows, group))
            chunks.append(
                _make_chunk(
                    text,
                    locator,
                    block_index=block_index,
                    ordinal=start_ordinal + offset,
                    document_id=document_id,
                )
            )
        return chunks


def verify_locator(chunk: Chunk, document: ParsedDocument) -> Locator:
    """Prove that ``chunk`` truthfully maps back to its source block in ``document``."""
    if not 0 <= chunk.block_index < len(document.blocks):
        raise ProvenanceError(f"chunk block_index {chunk.block_index} is out of range")
    if not chunk.text or not chunk.text.strip():
        raise ProvenanceError("chunk text must not be empty or whitespace-only")
    if _content_hash(chunk.text) != chunk.content_hash:
        raise ProvenanceError("chunk content_hash does not match chunk text")

    block = document.blocks[chunk.block_index]
    if chunk.locator.kind != block.locator.kind:
        raise ProvenanceError("chunk locator kind does not match its source block")

    if block.locator.kind in TABLE_LOCATOR_KINDS:
        _verify_table_chunk(chunk, block)
        return chunk.locator

    _verify_text_chunk(chunk, block)
    return chunk.locator


def _verify_text_chunk(chunk: Chunk, block: ParsedBlock) -> None:
    if block.locator.kind in _LINE_KINDS:
        expected_meta = replace(
            block.locator, start_line=None, end_line=None, char_start=None, char_end=None
        )
        actual_meta = replace(
            chunk.locator, start_line=None, end_line=None, char_start=None, char_end=None
        )
    else:
        expected_meta = replace(block.locator, char_start=None, char_end=None)
        actual_meta = replace(chunk.locator, char_start=None, char_end=None)
    if actual_meta != expected_meta:
        raise ProvenanceError("chunk locator metadata does not match its source block")

    c_start = chunk.locator.char_start
    c_end = chunk.locator.char_end
    if c_start is not None or c_end is not None:
        if c_start is None or c_end is None:
            raise ProvenanceError("chunk has incomplete character offsets")
        if c_end > len(block.text) or block.text[c_start:c_end] != chunk.text:
            raise ProvenanceError("chunk text does not match source block character offsets")
        spans = [(c_start, c_end)]
    else:
        spans = [(m.start(), m.end()) for m in re.finditer(re.escape(chunk.text), block.text)]
        if not spans:
            raise ProvenanceError("chunk text was not found in its source block")

    if block.locator.kind not in _LINE_KINDS:
        return

    base_line = block.locator.start_line or 1
    for span_start, span_end in spans:
        expected_start = base_line + block.text.count("\n", 0, span_start)
        adjusted_end = (
            span_end - 1 if span_end > span_start and block.text[span_end - 1] == "\n" else span_end
        )
        expected_end = base_line + block.text.count("\n", 0, adjusted_end)
        if (chunk.locator.start_line, chunk.locator.end_line) == (expected_start, expected_end):
            return
    raise ProvenanceError("chunk line numbers do not match its source block")


def _verify_table_chunk(chunk: Chunk, block: ParsedBlock) -> None:
    expected_locator = replace(block.locator, char_start=None, char_end=None)
    if replace(chunk.locator, cell_range=expected_locator.cell_range) != expected_locator:
        raise ProvenanceError("table chunk locator metadata does not match its source block")

    rows, has_real_rows = _table_rows(block)
    if not rows:
        raise ProvenanceError("source table block contains no rows")

    header_text = rows[0].text
    chunk_lines = chunk.text.split("\n")
    if not chunk_lines or chunk_lines[0] != header_text:
        raise ProvenanceError("table chunk header does not match source table header")

    chunk_data = chunk_lines[1:]
    data_rows = list(rows[1:])
    data_texts = [row.text for row in data_rows]
    use_excel_range = has_real_rows and block.locator.kind == LocatorKind.EXCEL_RANGE

    if not chunk_data and data_rows:
        raise ProvenanceError("table chunk is missing data rows")

    size = len(chunk_data)
    if size > len(data_texts):
        raise ProvenanceError("table chunk has more data rows than source table")

    matched_starts = [
        index
        for index in range(0, len(data_texts) - size + 1)
        if data_texts[index : index + size] == chunk_data
    ]
    if not matched_starts:
        raise ProvenanceError("table chunk rows do not appear consecutively in source table")

    if use_excel_range:
        _validate_excel_row_numbers(rows)
        valid_ranges = {
            _excel_cell_range(rows, data_rows[start : start + size]) for start in matched_starts
        }
        if chunk.locator.cell_range not in valid_ranges:
            raise ProvenanceError("table chunk cell_range does not match source row coordinates")
    elif chunk.locator.cell_range != block.locator.cell_range:
        raise ProvenanceError("table chunk cell_range does not match source block")


def _heading_text(line: str) -> str | None:
    match = ATX_HEADING_RE.fullmatch(line.strip())
    return match.group(1).strip() if match else None


def build_search_passages(chunks: list[Chunk]) -> list[Chunk]:
    """Omit standalone Markdown heading chunks whose next chunk carries that heading."""
    passages: list[Chunk] = []
    for index, chunk in enumerate(chunks):
        heading = (
            _heading_text(chunk.text)
            if chunk.locator.kind == LocatorKind.MARKDOWN_LINES
            else None
        )
        if heading and heading == chunk.locator.heading and len(heading) <= MAX_HEADING_CHARS:
            following = chunks[index + 1] if index + 1 < len(chunks) else None
            if (
                following is not None
                and following.document_id == chunk.document_id
                and following.ordinal == chunk.ordinal + 1
                and following.locator.kind == LocatorKind.MARKDOWN_LINES
                and following.locator.heading == heading
                and _heading_text(following.text.split("\n", 1)[0]) is None
            ):
                continue
        passages.append(chunk)
    return passages


__all__ = ["Chunker", "build_search_passages", "count_tokens", "verify_locator"]
