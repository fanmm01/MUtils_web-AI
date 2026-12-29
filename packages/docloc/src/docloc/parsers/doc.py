"""Pure-Python legacy Word (.doc) parsing via olefile + built-in RTF reader (zero LibreOffice)."""

from __future__ import annotations

import bisect
import codecs
import contextlib
import heapq
import importlib.util
import io
import struct
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument, TableRow
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    ParseOptions,
    ParserCapability,
    compute_decompression_limit,
    missing_dependency_hint,
    read_limited,
)
from docloc.parsers.docx import DocxParser
from docloc.parsers.html import HtmlParser
from docloc.parsers.rtf import parse_rtf_blocks

_OLEFILE_HINT = missing_dependency_hint("olefile")

_ZIP_MAGIC = b"PK\x03\x04"
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_WORD97_IDENT = 0xA5EC
_LEGACY_WORD_IDENTS = frozenset({0xA5DC, 0xA5DB})
_FLAG_ENCRYPTED = 0x0100
_FLAG_WHICH_TBL_STM = 0x0200
_PAPX_BTE_PAIR_INDEX = 13  # FibRgFcLcb97.fcPlcfBtePapx (0x0102 in Word 97)
_CLX_PAIR_INDEX = 33  # FibRgFcLcb97.fcClx (0x01A2 in Word 97)
_HTML_PREFIXES = ("<html", "<!doctype html", "<head", "<body", "<meta")
_DOC_MAX_DECODED_CHARS_FLOOR = 64 * 1024
_DOC_MAX_DECODED_CHARS_RATIO = 16
_DOC_HARD_MAX_DECODED_CHARS = 8_000_000
_DOC_SPRM_STEP_FLOOR = 32_768
_DOC_SPRM_STEP_RATIO = 2

# MS-DOC paragraph/table SPRM opcodes
_SPRM_PF_IN_TABLE = 0x2416
_SPRM_PF_TTP = 0x2417
_SPRM_P_ITAP = 0x6649
_SPRM_P_HUGE_PAPX_OLD = 0x6645
_SPRM_P_HUGE_PAPX = 0x6646
_SPRM_P_CHG_TABS = 0xC615
_SPRM_T_DEF_TABLE_10 = 0xD606
_SPRM_T_DEF_TABLE = 0xD608


@dataclass(frozen=True, slots=True)
class _PapFlags:
    in_table: bool = False
    is_ttp: bool = False
    itap: int = 0


class _PapxLookup:
    """Binary-searchable disjoint interval map of WordDocument offsets to MS-DOC PAP flags."""

    def __init__(self, spans: list[tuple[int, int, _PapFlags]]) -> None:
        valid = [(start, end, flags) for start, end, flags in spans if end > start]
        if not valid:
            self._starts: list[int] = []
            self._ends: list[int] = []
            self._flags: list[_PapFlags] = []
            return

        # Sort by start ascending, then end descending so nested inner spans get higher rank
        # than enclosing spans sharing the same start; Timsort stability preserves later-wins
        # for identical spans.
        valid.sort(key=lambda item: (item[0], -item[1]))

        # Fast path for the common non-overlapping case.
        disjoint = True
        for idx in range(len(valid) - 1):
            if valid[idx][1] > valid[idx + 1][0]:
                disjoint = False
                break

        if disjoint:
            self._starts = [item[0] for item in valid]
            self._ends = [item[1] for item in valid]
            self._flags = [item[2] for item in valid]
            return

        # Sweep-line normalization into sorted disjoint intervals (highest rank wins).
        coords = sorted({pt for start, end, _ in valid for pt in (start, end)})
        active: list[tuple[int, int, _PapFlags]] = []
        out_starts: list[int] = []
        out_ends: list[int] = []
        out_flags: list[_PapFlags] = []
        span_idx = 0
        total_spans = len(valid)

        for coord_idx in range(len(coords) - 1):
            x0 = coords[coord_idx]
            x1 = coords[coord_idx + 1]
            while span_idx < total_spans and valid[span_idx][0] == x0:
                _, end, flags = valid[span_idx]
                heapq.heappush(active, (-span_idx, end, flags))
                span_idx += 1
            while active and active[0][1] <= x0:
                heapq.heappop(active)
            if not active:
                continue
            top_flags = active[0][2]
            if out_ends and out_ends[-1] == x0 and out_flags[-1] == top_flags:
                out_ends[-1] = x1
            else:
                out_starts.append(x0)
                out_ends.append(x1)
                out_flags.append(top_flags)

        self._starts = out_starts
        self._ends = out_ends
        self._flags = out_flags

    def __bool__(self) -> bool:
        return bool(self._starts)

    def lookup(self, fc: int) -> _PapFlags | None:
        idx = bisect.bisect_right(self._starts, fc) - 1
        if idx >= 0 and fc < self._ends[idx]:
            return self._flags[idx]
        return None


def _looks_like_html(data: bytes) -> bool:
    sample = data[:4096]
    if sample.startswith(codecs.BOM_UTF32_LE):
        text = sample[4:].decode("utf-32-le", errors="ignore")
    elif sample.startswith(codecs.BOM_UTF32_BE):
        text = sample[4:].decode("utf-32-be", errors="ignore")
    elif sample.startswith(codecs.BOM_UTF16_LE):
        text = sample[2:].decode("utf-16-le", errors="ignore")
    elif sample.startswith(codecs.BOM_UTF16_BE):
        text = sample[2:].decode("utf-16-be", errors="ignore")
    elif sample.startswith(codecs.BOM_UTF8):
        text = sample[len(codecs.BOM_UTF8) :].decode("utf-8", errors="ignore")
    else:
        text = sample.decode("latin-1")

    rest = text.lstrip().lower()
    while rest:
        if rest.startswith("<!--"):
            end = rest.find("-->", 4)
            if end == -1:
                return False
            rest = rest[end + 3 :].lstrip()
        elif rest.startswith("<?xml"):
            end = rest.find("?>", 5)
            if end == -1:
                return False
            rest = rest[end + 2 :].lstrip()
        else:
            break
    return any(rest.startswith(prefix) for prefix in _HTML_PREFIXES)


def _strip_field_instructions(chars: list[tuple[str, int]]) -> tuple[list[tuple[str, int]], bool]:
    """Drop balanced Word field instruction spans (0x13..0x14/0x15), keeping unmatched text."""
    open_stack: list[list[int | None]] = []
    drop_ranges: list[tuple[int, int]] = []
    for idx, (ch, _fc) in enumerate(chars):
        code = ord(ch)
        if code == 0x13:
            open_stack.append([idx, None])
        elif code == 0x14:
            if open_stack and open_stack[-1][1] is None:
                open_stack[-1][1] = idx
        elif code == 0x15:
            if open_stack:
                begin_idx, sep_idx = open_stack.pop()
                assert begin_idx is not None
                end_idx = sep_idx if sep_idx is not None else idx
                drop_ranges.append((begin_idx, end_idx))

    has_unclosed = bool(open_stack)
    if not drop_ranges:
        if not has_unclosed:
            return chars, False
        return [(ch, fc) for ch, fc in chars if ord(ch) not in (0x13, 0x14, 0x15)], True

    diff = [0] * (len(chars) + 1)
    for start, end in drop_ranges:
        diff[start] += 1
        diff[end + 1] -= 1

    out: list[tuple[str, int]] = []
    active_drops = 0
    for idx, item in enumerate(chars):
        active_drops += diff[idx]
        if active_drops > 0 or ord(item[0]) in (0x13, 0x14, 0x15):
            continue
        out.append(item)
    return out, has_unclosed


def _clean_fragment(text: str) -> str:
    cleaned = text.replace("\x0b", "\n").replace("\xa0", " ").replace("\x1e", "-")
    chars = [ch for ch in cleaned if ord(ch) >= 0x20 or ch in ("\t", "\n")]
    lines = [" ".join(line.split()) for line in "".join(chars).split("\n")]
    return "\n".join(line for line in lines if line)


def _sprm_operand_size(buf: bytes, pos: int, sprm: int) -> int | None:
    """Return byte length of a single MS-DOC Prl operand starting at ``pos``."""
    spra = (sprm >> 13) & 0x07
    if spra in (0, 1):
        return 1
    if spra in (2, 4, 5):
        return 2
    if spra == 3:
        return 4
    if spra == 7:
        return 3
    # spra == 6: variable length
    if sprm in (_SPRM_T_DEF_TABLE, _SPRM_T_DEF_TABLE_10):
        if pos + 2 > len(buf):
            return None
        (cb,) = struct.unpack_from("<H", buf, pos)
        return max(2, int(cb) + 1)
    if pos >= len(buf):
        return None
    cb_byte = buf[pos]
    if sprm == _SPRM_P_CHG_TABS and cb_byte == 255:
        cur = pos + 1
        if cur >= len(buf):
            return None
        c_del = buf[cur]
        cur += 1 + 4 * c_del
        if cur >= len(buf):
            return None
        c_add = buf[cur]
        cur += 1 + 3 * c_add
        return cur - pos
    return 1 + cb_byte


_HugePapxDelta = tuple[bool | None, bool | None, int | None]


class _SprmStepBudget:
    """Cumulative SPRM evaluation step budget proportional to stream byte size."""

    __slots__ = ("_stream_bytes", "_data_accounted", "limit", "steps")

    def __init__(self, initial_stream_bytes: int) -> None:
        self._stream_bytes = max(0, initial_stream_bytes)
        self._data_accounted = False
        self.steps = 0
        self.limit = self._compute_limit()

    def _compute_limit(self) -> int:
        return min(
            _DOC_HARD_MAX_DECODED_CHARS,
            max(_DOC_SPRM_STEP_FLOOR, self._stream_bytes * _DOC_SPRM_STEP_RATIO),
        )

    def account_data_stream(self, size: int) -> None:
        if not self._data_accounted:
            self._data_accounted = True
            self._stream_bytes += max(0, size)
            self.limit = self._compute_limit()

    def consume(self) -> None:
        self.steps += 1
        if self.steps > self.limit:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)


def _eval_grpprl_delta(
    buf: bytes,
    data_loader: Callable[[], bytes | None] | None,
    *,
    depth: int = 0,
    huge_cache: dict[tuple[int, int], _HugePapxDelta] | None = None,
    step_budget: _SprmStepBudget | None = None,
) -> _HugePapxDelta:
    in_table: bool | None = None
    is_ttp: bool | None = None
    itap: int | None = None
    pos = 0
    end = len(buf)
    while pos + 2 <= end:
        if step_budget is not None:
            step_budget.consume()
        (sprm,) = struct.unpack_from("<H", buf, pos)
        op_pos = pos + 2
        op_size = _sprm_operand_size(buf, op_pos, sprm)
        if op_size is None or op_pos + op_size > end:
            break

        if sprm == _SPRM_PF_IN_TABLE and op_size >= 1:
            in_table = buf[op_pos] != 0
        elif sprm == _SPRM_PF_TTP and op_size >= 1:
            is_ttp = buf[op_pos] != 0
        elif sprm == _SPRM_P_ITAP and op_size >= 4:
            (itap_val,) = struct.unpack_from("<i", buf, op_pos)
            itap = max(0, itap_val)
        elif (
            sprm in (_SPRM_P_HUGE_PAPX, _SPRM_P_HUGE_PAPX_OLD)
            and op_size >= 4
            and data_loader is not None
            and depth < 1
        ):
            data_stream = data_loader()
            if data_stream is not None:
                if step_budget is not None:
                    step_budget.account_data_stream(len(data_stream))
                (data_off,) = struct.unpack_from("<I", buf, op_pos)
                if data_off + 2 <= len(data_stream):
                    (cb_huge,) = struct.unpack_from("<H", data_stream, data_off)
                    huge_end = data_off + 2 + cb_huge
                    if huge_end <= len(data_stream):
                        cache_key = (data_off, cb_huge)
                        delta = huge_cache.get(cache_key) if huge_cache is not None else None
                        if delta is None:
                            delta = _eval_grpprl_delta(
                                data_stream[data_off + 2 : huge_end],
                                data_loader,
                                depth=depth + 1,
                                huge_cache=huge_cache,
                                step_budget=step_budget,
                            )
                            if huge_cache is not None:
                                huge_cache[cache_key] = delta
                        d_in_table, d_is_ttp, d_itap = delta
                        if d_in_table is not None:
                            in_table = d_in_table
                        if d_is_ttp is not None:
                            is_ttp = d_is_ttp
                        if d_itap is not None:
                            itap = d_itap

        pos = op_pos + op_size

    return in_table, is_ttp, itap


def _apply_grpprl(
    buf: bytes,
    data_loader: Callable[[], bytes | None] | None,
    *,
    in_table: bool = False,
    is_ttp: bool = False,
    itap: int = 0,
    depth: int = 0,
    huge_cache: dict[tuple[int, int], _HugePapxDelta] | None = None,
    step_budget: _SprmStepBudget | None = None,
) -> tuple[bool, bool, int]:
    d_in_table, d_is_ttp, d_itap = _eval_grpprl_delta(
        buf,
        data_loader,
        depth=depth,
        huge_cache=huge_cache,
        step_budget=step_budget,
    )
    return (
        in_table if d_in_table is None else d_in_table,
        is_ttp if d_is_ttp is None else d_is_ttp,
        itap if d_itap is None else d_itap,
    )


def _parse_grpprl(
    buf: bytes,
    data_loader: Callable[[], bytes | None] | None,
    *,
    huge_cache: dict[tuple[int, int], _HugePapxDelta] | None = None,
    step_budget: _SprmStepBudget | None = None,
) -> _PapFlags:
    in_table, is_ttp, itap = _apply_grpprl(
        buf,
        data_loader,
        huge_cache=huge_cache,
        step_budget=step_budget,
    )
    if itap > 0 or is_ttp:
        in_table = True
        if itap == 0:
            itap = 1
    elif in_table and itap == 0:
        itap = 1
    return _PapFlags(in_table=in_table, is_ttp=is_ttp, itap=itap)


def _load_papx_lookup(
    wd: bytes,
    tbl: bytes,
    data_loader: Callable[[], bytes | None] | None,
    fc_papx: int,
    lcb_papx: int,
) -> _PapxLookup:
    """Decode MS-DOC PlcfBtePapx + 512-byte PapxFkp pages for exact table row boundaries."""
    if lcb_papx < 12 or fc_papx + lcb_papx > len(tbl) or (lcb_papx - 4) % 8 != 0:
        return _PapxLookup([])

    plc = tbl[fc_papx : fc_papx + lcb_papx]
    entry_count = (lcb_papx - 4) // 8
    pn_base = 4 * (entry_count + 1)
    spans: list[tuple[int, int, _PapFlags]] = []
    seen_pages: set[int] = set()
    huge_cache: dict[tuple[int, int], _HugePapxDelta] = {}
    step_budget = _SprmStepBudget(len(wd) + len(tbl))

    for idx in range(entry_count):
        (pn_raw,) = struct.unpack_from("<I", plc, pn_base + idx * 4)
        pn = pn_raw & 0x003FFFFF
        if pn in seen_pages:
            continue
        seen_pages.add(pn)
        page_off = pn * 512
        if page_off + 512 > len(wd):
            continue
        fkp = wd[page_off : page_off + 512]
        cpara = fkp[511]
        if cpara == 0:
            continue
        bx_base = 4 * (cpara + 1)
        if bx_base + cpara * 13 > 511:
            continue

        rgfc = struct.unpack_from(f"<{cpara + 1}I", fkp, 0)
        page_papx_cache: dict[int, _PapFlags | None] = {}
        for p_idx in range(cpara):
            fc_start = rgfc[p_idx]
            fc_end = rgfc[p_idx + 1]
            if fc_end <= fc_start:
                continue
            b_offset = fkp[bx_base + p_idx * 13]
            if b_offset == 0:
                spans.append((fc_start, fc_end, _PapFlags()))
                continue
            if b_offset in page_papx_cache:
                cached = page_papx_cache[b_offset]
                if cached is not None:
                    spans.append((fc_start, fc_end, cached))
                continue
            papx_off = b_offset * 2
            if papx_off >= 511:
                page_papx_cache[b_offset] = None
                continue
            cb = fkp[papx_off]
            if cb == 0:
                if papx_off + 2 > 511:
                    page_papx_cache[b_offset] = None
                    continue
                cb_words = fkp[papx_off + 1]
                grp_start = papx_off + 2
                grp_len = cb_words * 2
            else:
                grp_start = papx_off + 1
                grp_len = cb * 2 - 1
            if grp_len < 2 or grp_start + grp_len > 511:
                page_papx_cache[b_offset] = None
                continue
            # First 2 bytes of PapxInFkp grpprlInPapx are istd (style index).
            prls = fkp[grp_start + 2 : grp_start + grp_len]
            parsed_flags = _parse_grpprl(
                prls,
                data_loader,
                huge_cache=huge_cache,
                step_budget=step_budget,
            )
            page_papx_cache[b_offset] = parsed_flags
            spans.append((fc_start, fc_end, parsed_flags))

    return _PapxLookup(spans)


class _DocBlockAccumulator:
    """Shared paragraph and table block emitter for MS-DOC extraction paths."""

    def __init__(self) -> None:
        self.blocks: list[ParsedBlock] = []
        self._para_index = 0
        self._table_index = 0

    def emit_paragraph(self, fragment: str) -> None:
        text = _clean_fragment(fragment)
        if not text:
            return
        self.blocks.append(
            ParsedBlock(
                text=text,
                locator=Locator(kind=LocatorKind.WORD_PARAGRAPH, paragraph=self._para_index),
            )
        )
        self._para_index += 1

    def emit_table(self, rows: list[TableRow]) -> None:
        if not rows:
            return
        self.blocks.append(
            ParsedBlock(
                text="\n".join(row.text for row in rows),
                locator=Locator(kind=LocatorKind.WORD_TABLE, table=self._table_index),
                rows=tuple(rows),
            )
        )
        self._table_index += 1
        rows.clear()


def _extract_blocks_with_papx(
    visible: list[tuple[str, int]],
    papx: _PapxLookup,
) -> list[ParsedBlock]:
    """Spec-accurate MS-DOC block extraction driven by PapxFkp sprmPFInTable / sprmPFTtp."""
    acc = _DocBlockAccumulator()
    current_table: list[TableRow] = []
    raw_row_number = 0
    current_row: list[str] = []
    cell_parts: list[str] = []
    token: list[str] = []

    def flush_table() -> None:
        nonlocal raw_row_number
        acc.emit_table(current_table)
        raw_row_number = 0

    def commit_cell() -> None:
        tail = " ".join(_clean_fragment("".join(token)).split())
        token.clear()
        if tail:
            cell_parts.append(tail)
        current_row.append(" ".join(cell_parts))
        cell_parts.clear()

    def commit_row() -> None:
        nonlocal raw_row_number
        raw_row_number += 1
        if any(current_row):
            current_table.append(TableRow(row_number=raw_row_number, cells=tuple(current_row)))
        current_row.clear()

    for ch, fc in visible:
        if ch == "\x07":
            pflags = papx.lookup(fc) or _PapFlags(in_table=True, itap=1)
            if pflags.is_ttp and pflags.itap <= 1:
                leftover = " ".join(_clean_fragment("".join(token)).split())
                token.clear()
                if leftover or cell_parts:
                    if leftover:
                        cell_parts.append(leftover)
                    current_row.append(" ".join(cell_parts))
                    cell_parts.clear()
                commit_row()
            else:
                commit_cell()
        elif ch in ("\r", "\x0c"):
            pflags = papx.lookup(fc) or _PapFlags()
            if pflags.in_table or pflags.itap >= 1:
                # Multi-paragraph cell or nested inner table cell: stay inside the outer cell.
                part = " ".join(_clean_fragment("".join(token)).split())
                token.clear()
                if part:
                    cell_parts.append(part)
            else:
                if current_row or cell_parts:
                    commit_cell()
                    commit_row()
                fragment = "".join(token)
                token.clear()
                flush_table()
                acc.emit_paragraph(fragment)
        else:
            token.append(ch)

    if current_row or cell_parts:
        leftover = " ".join(_clean_fragment("".join(token)).split())
        token.clear()
        if leftover:
            cell_parts.append(leftover)
        if cell_parts:
            current_row.append(" ".join(cell_parts))
            cell_parts.clear()
        commit_row()
    flush_table()
    if token:
        acc.emit_paragraph("".join(token))

    return acc.blocks


def _extract_blocks_fallback(visible: list[tuple[str, int]]) -> list[ParsedBlock]:
    """Header-width fallback only when a stripped .doc carries no PlcfBtePapx table."""
    acc = _DocBlockAccumulator()
    current_table: list[TableRow] = []
    expected_cols: int | None = None
    current_row: list[str] = []
    token: list[str] = []

    def flush_table() -> None:
        nonlocal expected_cols
        acc.emit_table(current_table)
        expected_cols = None

    def commit_row() -> None:
        nonlocal expected_cols
        if any(current_row):
            if expected_cols is None:
                expected_cols = len(current_row)
            current_table.append(
                TableRow(row_number=len(current_table) + 1, cells=tuple(current_row))
            )
        current_row.clear()

    for ch, _ in visible:
        if ch == "\x07":
            cell_text = " ".join(_clean_fragment("".join(token)).split())
            token.clear()
            can_end_row = bool(current_row) and (
                expected_cols is None or len(current_row) >= expected_cols
            )
            if not cell_text and can_end_row:
                commit_row()
            else:
                current_row.append(cell_text)
        elif ch in ("\r", "\x0c"):
            if current_row:
                part = " ".join(_clean_fragment("".join(token)).split())
                token.clear()
                if part:
                    current_row.append(part)
                commit_row()
            else:
                fragment = "".join(token)
                token.clear()
                flush_table()
                acc.emit_paragraph(fragment)
        else:
            token.append(ch)

    if current_row:
        tail_cell = " ".join(_clean_fragment("".join(token)).split())
        token.clear()
        if tail_cell:
            current_row.append(tail_cell)
        commit_row()
    flush_table()
    if token:
        acc.emit_paragraph("".join(token))

    return acc.blocks


def _read_ole_stream(ole: Any, name: str, remaining: int) -> tuple[bytes, int]:
    if remaining < 1:
        raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
    stream = ole.openstream(name)
    try:
        payload = read_limited(stream, remaining)
    finally:
        with contextlib.suppress(Exception):
            stream.close()
    return payload, remaining - len(payload)


def _decode_piece_table(
    wd: bytes,
    tbl: bytes,
    fc_clx: int,
    lcb_clx: int,
    ccp_text: int,
    *,
    max_units: int | None = None,
) -> list[tuple[str, int]]:
    """Decode main-document characters paired with their WordDocument byte offsets."""
    if fc_clx + lcb_clx > len(tbl) or lcb_clx < 5:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "DOC piece table (Clx) range is out of bounds")
    if ccp_text == 0:
        return []

    clx = tbl[fc_clx : fc_clx + lcb_clx]
    pos = 0
    while pos < len(clx) and clx[pos] == 0x01:
        if pos + 3 > len(clx):
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "truncated Prc entry in DOC Clx")
        (cb_grpprl,) = struct.unpack_from("<H", clx, pos + 1)
        pos += 3 + cb_grpprl

    if pos + 5 > len(clx) or clx[pos] != 0x02:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "missing Pcdt entry in DOC piece table")

    (pcdt_len,) = struct.unpack_from("<I", clx, pos + 1)
    plc_start = pos + 5
    plc_end = plc_start + pcdt_len
    if plc_end > len(clx) or pcdt_len < 4 or (pcdt_len - 4) % 12 != 0:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "invalid PlcPcd size in DOC piece table")

    plc = clx[plc_start:plc_end]
    piece_count = (pcdt_len - 4) // 12
    cps = struct.unpack_from(f"<{piece_count + 1}I", plc, 0)
    pcd_base = 4 * (piece_count + 1)

    result: list[tuple[str, int]] = []
    units_collected = 0
    for idx in range(piece_count):
        cp_start = cps[idx]
        cp_end = cps[idx + 1]
        if cp_end < cp_start:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "non-monotonic CP offset in DOC PlcPcd")
        unit_count = cp_end - cp_start
        if unit_count == 0:
            continue
        remaining = ccp_text - units_collected
        if remaining <= 0:
            break
        take = min(unit_count, remaining)
        if max_units is not None and units_collected + take > max_units:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        (fc_raw,) = struct.unpack_from("<I", plc, pcd_base + idx * 8 + 2)
        compressed = bool(fc_raw & 0x40000000)
        fc = fc_raw & 0x3FFFFFFF
        if compressed:
            byte_off = fc // 2
            byte_end = byte_off + take
            if byte_end > len(wd):
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT, "compressed DOC piece exceeds WordDocument stream"
                )
            decoded = wd[byte_off:byte_end].decode("cp1252", errors="replace")
            for offset, ch in enumerate(decoded):
                result.append((ch, byte_off + offset))
        else:
            byte_off = fc
            byte_end = byte_off + take * 2
            if byte_end > len(wd):
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT, "Unicode DOC piece exceeds WordDocument stream"
                )
            decoded = wd[byte_off:byte_end].decode("utf-16-le", errors="replace")
            cur = byte_off
            for ch in decoded:
                result.append((ch, cur))
                cur += 4 if ord(ch) > 0xFFFF else 2
        units_collected += take

    return result


def _parse_ole2_doc(data: bytes, options: ParseOptions, source_name: str) -> ParsedDocument:
    try:
        import olefile
    except ImportError as exc:
        raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _OLEFILE_HINT) from exc

    stream_budget = compute_decompression_limit(options.max_bytes, len(data))
    max_units = min(
        stream_budget,
        max(_DOC_MAX_DECODED_CHARS_FLOOR, len(data) * _DOC_MAX_DECODED_CHARS_RATIO),
        _DOC_HARD_MAX_DECODED_CHARS,
    )
    remaining_budget = stream_budget
    ole = None
    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
        if not ole.exists("WordDocument"):
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, "OLE2 container has no WordDocument stream"
            )
        wd, remaining_budget = _read_ole_stream(ole, "WordDocument", remaining_budget)
        if len(wd) < 0x24:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "WordDocument stream is truncated")

        (w_ident,) = struct.unpack_from("<H", wd, 0x0000)
        if w_ident in _LEGACY_WORD_IDENTS:
            raise ParseError(
                ErrorCode.UNSUPPORTED_FORMAT,
                "Word 6.0/95 binary .doc files are not supported",
            )
        if w_ident != _WORD97_IDENT:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "unrecognized Word binary signature")

        (flags,) = struct.unpack_from("<H", wd, 0x000A)
        if flags & _FLAG_ENCRYPTED:
            raise ParseError(ErrorCode.ENCRYPTED_DOCUMENT, "DOC document is encrypted")

        table_name = "1Table" if (flags & _FLAG_WHICH_TBL_STM) else "0Table"
        if not ole.exists(table_name):
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, f"DOC container is missing required {table_name} stream"
            )
        tbl, remaining_budget = _read_ole_stream(ole, table_name, remaining_budget)

        data_cache: list[bytes | None] = []

        def load_data_stream() -> bytes | None:
            nonlocal remaining_budget
            if data_cache:
                return data_cache[0]
            if not ole.exists("Data"):
                data_cache.append(None)
                return None
            payload, remaining_budget = _read_ole_stream(ole, "Data", remaining_budget)
            data_cache.append(payload)
            return payload

        # Traverse variable-length Word 97-2003 FIB sections safely.
        (csw,) = struct.unpack_from("<H", wd, 0x0020)
        cslw_pos = 0x0022 + 2 * csw
        if cslw_pos + 2 > len(wd):
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "DOC FIB FibRgW97 is truncated")
        (cslw,) = struct.unpack_from("<H", wd, cslw_pos)
        if cslw < 4 or cslw_pos + 2 + 4 * cslw + 2 > len(wd):
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "DOC FIB FibRgLw97 is truncated")
        (ccp_text,) = struct.unpack_from("<I", wd, cslw_pos + 2 + 3 * 4)

        cb_pos = cslw_pos + 2 + 4 * cslw
        (cb_rg_fc_lcb,) = struct.unpack_from("<H", wd, cb_pos)
        clx_pair_pos = cb_pos + 2 + _CLX_PAIR_INDEX * 8
        if cb_rg_fc_lcb <= _CLX_PAIR_INDEX or clx_pair_pos + 8 > len(wd):
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "DOC FIB does not contain fcClx/lcbClx")
        fc_clx, lcb_clx = struct.unpack_from("<II", wd, clx_pair_pos)

        papx_pair_pos = cb_pos + 2 + _PAPX_BTE_PAIR_INDEX * 8
        fc_papx, lcb_papx = struct.unpack_from("<II", wd, papx_pair_pos)
        papx = _load_papx_lookup(wd, tbl, load_data_stream, fc_papx, lcb_papx)

        chars_with_fc = _decode_piece_table(
            wd, tbl, fc_clx, lcb_clx, ccp_text, max_units=max_units
        )
        visible, has_unclosed_field = _strip_field_instructions(chars_with_fc)
        diagnostics = [
            "parsed binary Word 97-2003 stream via olefile "
            "(complex textboxes/equations may be omitted)"
        ]
        if has_unclosed_field:
            diagnostics.append("DOC contains unclosed field marker; preserved trailing text")
        if papx:
            blocks = _extract_blocks_with_papx(visible, papx)
        else:
            blocks = _extract_blocks_fallback(visible)
            if any(b.locator.kind == LocatorKind.WORD_TABLE for b in blocks):
                diagnostics.append(
                    "DOC lacks PlcfBtePapx metadata; used header-width fallback for table rows"
                )
        return ParsedDocument(
            blocks=blocks,
            source_name=source_name,
            format="doc",
            diagnostics=diagnostics,
        )
    except ParseError:
        raise
    except Exception as exc:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "DOC document could not be opened") from exc
    finally:
        if ole is not None:
            with contextlib.suppress(Exception):
                ole.close()


def _parse_rtf_doc(data: bytes, options: ParseOptions, source_name: str) -> ParsedDocument:
    blocks = parse_rtf_blocks(data, options)
    return ParsedDocument(
        blocks=blocks,
        source_name=source_name,
        format="doc",
        diagnostics=["detected RTF content with .doc extension"],
    )


class DocParser:
    """Parse legacy Word (.doc) documents in pure Python without LibreOffice."""

    extensions: tuple[str, ...] = ("doc",)

    def check_capability(self, kind: str) -> ParserCapability:
        missing: list[str] = []
        if importlib.util.find_spec("olefile") is None:
            missing.append("olefile")
        if missing:
            return ParserCapability(
                kind=kind,
                available=False,
                diagnostic=missing_dependency_hint(tuple(missing)),
            )
        return ParserCapability(kind=kind, available=True)

    def parse(
        self,
        data: bytes,
        options: ParseOptions,
        *,
        kind: str = "doc",
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        if data.startswith(_ZIP_MAGIC):
            doc = DocxParser().parse(data, options, kind="docx", source_name=source_name)
            doc.format = "doc"
            doc.diagnostics.insert(0, "detected OOXML .docx content with .doc extension")
            return doc

        rtf_probe = data[len(codecs.BOM_UTF8) :] if data.startswith(codecs.BOM_UTF8) else data
        if rtf_probe.lstrip().startswith(b"{\\rtf"):
            return _parse_rtf_doc(rtf_probe, options, source_name)

        if _looks_like_html(data):
            doc = HtmlParser().parse(data, options, kind="html", source_name=source_name)
            doc.format = "doc"
            doc.diagnostics.insert(0, "detected HTML content with .doc extension")
            return doc

        if data.startswith(_OLE2_MAGIC):
            return _parse_ole2_doc(data, options, source_name)

        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "file is not a valid DOC document")


__all__ = ["DocParser"]
